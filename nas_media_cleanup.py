#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["requests>=2.31"]
# ///
"""NAS media cleanup: rate films with OMDb and sort them into genre folders.

Pipeline. Each step is a subcommand; all of them read and write one local
record per film, library.json in the workdir, keyed on the IMDb id:

  migrate   one-off: build library.json from films_enriched.csv, overrides.csv
            and the lookup caches (no online lookups)               -> library.json
  scan      list film folders under the source folder, parse title/year; new
            folders get a record, existing films keep theirs        -> library.json
  enrich    resolve identity, ratings and genre via OMDb, then TMDB/TVDB, only
            for films with no match yet (or --refresh)              -> library.json
  franchise tag each film with its Wikidata film-series franchise and
            superhero flag, keyed on its IMDb id, via its own cache -> library.json
  report    list low-rated films for review    -> purge.md (in this repo) + low_rated.csv
            (films in a trilogy/box set are held back separately). Tick a film
            in purge.md to keep it; the tick is remembered in library.json.
  tidy      strip everything but video and subtitle files from each
            film folder                                               -> tidy.csv
  move      move films into <dest>/<Genre>/<folder> (a franchise shared by
            several films nests under its genre; superhero films land in
            <dest>/Superhero/); dry-run unless --apply                -> moves.csv
  dedupe    delete the lower-resolution copy of a film held in two or more
            folders (dry-run unless --apply); doubtful films are only listed -> dedupe_report.csv
  rename    rename each film's release folder to "Title (Year)" (from its
            record, never the old name); dry-run unless --apply; --undo LOG
            reverses a run                                           -> renames.csv
  purge     delete the unticked films listed in purge.md (dry-run unless --apply)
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
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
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


# ------------------------------------------------------------------------ library

# One local record per film, in library.json in the workdir. Every command reads
# it; scan, enrich, franchise, report, move --apply and purge --apply write it.
# Shape: {"version": 1, "films": {<key>: <record>}} where the key is the IMDb id
# ("tt0111161"), or "x:<12 hex>" (a hash of the first path seen) for a film with
# no id yet (new, not found, an episode). A record is
#   imdb_id, status (new|matched|no_genre|not_found|deferred|tv|error: ...),
#   title, year, type, source (omdb|tmdb|tvdb), imdb_rating, imdb_votes,
#   rt_rating, metacritic, genres {source: [names]}, genre (the chosen one),
#   franchise, superhero, files [{path, filename, title, year}],
#   override (the overrides.csv match applied), refresh (true = look it up again),
#   manual {genre, series, decision: keep|purge}: hand-set, never overwritten.
# Top level also has manual_by_id {<imdb id>: manual}: the manual fields of a film
# whose last file scan found gone, put back by rekey() when enrich files a record
# under that id again.
LIBRARY_FILE = "library.json"
LIBRARY_VERSION = 1
RESOLVED = {"matched", "no_genre", "tv"}   # statuses enrich does not look up again


def fallback_key(path: str, taken=()) -> str:
    """x:<hash of the path>; a key already in `taken` (a record moved off that
    path keeps its old key) gets a numbered variant instead of being replaced."""
    n, key = 0, "x:" + hashlib.sha1(path.encode()).hexdigest()[:12]
    while key in taken:
        n += 1
        key = "x:" + hashlib.sha1(f"{path}#{n}".encode()).hexdigest()[:12]
    return key


def load_library(workdir: Path, create: bool = False) -> dict:
    p = workdir / LIBRARY_FILE
    if p.exists():
        return json.loads(p.read_text())
    if create:
        return {"version": LIBRARY_VERSION, "films": {}}
    sys.exit(f"error: {p} is missing - run `migrate` (from films_enriched.csv) or `scan` first")


def save_library(workdir: Path, lib: dict) -> None:
    p = workdir / LIBRARY_FILE
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(lib, indent=1, ensure_ascii=False))
    tmp.replace(p)


def _num(v, cast):
    try:
        return cast(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _s(v) -> str:
    return "" if v is None else str(v)


def new_record(path: str, filename: str, title: str, year: str) -> dict:
    return {"imdb_id": "", "status": "new", "title": "", "year": "", "type": "", "source": "",
            "imdb_rating": None, "imdb_votes": "", "rt_rating": None, "metacritic": None,
            "genres": {}, "genre": "", "franchise": "", "superhero": False,
            "files": [{"path": path, "filename": filename, "title": title, "year": year}],
            "override": {}, "manual": {}}


def apply_result(rec: dict, row: dict) -> None:
    """Copy one enrich result row (the CSV-shaped dict) into its record."""
    rec["status"] = row["status"]
    rec["imdb_id"] = row.get("imdb_id", "")
    rec["title"], rec["year"] = row.get("matched_title", ""), row.get("matched_year", "")
    rec["type"], rec["source"] = row.get("type", ""), row.get("source", "")
    rec["imdb_rating"] = _num(row.get("imdb_rating"), float)
    rec["imdb_votes"] = row.get("imdb_votes", "")
    rec["rt_rating"] = _num(row.get("rt_rating"), int)
    rec["metacritic"] = _num(row.get("metacritic"), int)
    rec["genre"] = row.get("main_genre", "")
    names = split_genres(row.get("genres", ""))
    if row.get("source") and names:
        rec.setdefault("genres", {})[row["source"]] = names


def library_rows(lib: dict) -> list[dict]:
    """One CSV-shaped row per film file, for the commands that plan on rows.

    Manual genre/series replace the looked-up ones here, so move and report see
    the operator's choice without the looked-up data being lost."""
    rows = []
    for key, rec in lib["films"].items():
        man = rec.get("manual") or {}
        names = (rec.get("genres") or {}).get(rec.get("source", "")) or []
        genre = rec.get("genre", "")
        if man.get("genre"):
            names, genre = [man["genre"]], man["genre"]
        for f in rec["files"]:
            rows.append({
                "path": f["path"], "filename": f["filename"], "title": f["title"], "year": f["year"],
                "status": rec.get("status", ""), "matched_title": rec.get("title", ""),
                "matched_year": rec.get("year", ""), "imdb_id": rec.get("imdb_id", ""),
                "type": rec.get("type", ""), "imdb_rating": _s(rec.get("imdb_rating")),
                "imdb_votes": rec.get("imdb_votes", ""), "rt_rating": _s(rec.get("rt_rating")),
                "metacritic": _s(rec.get("metacritic")), "main_genre": genre,
                "genres": ", ".join(names), "source": rec.get("source", ""),
                "franchise": man.get("series") or rec.get("franchise", ""),
                "superhero": "1" if rec.get("superhero") else "",
                "key": key, "decision": man.get("decision", "")})
    return rows


def path_index(lib: dict) -> dict[str, str]:
    """Video path -> record key."""
    return {f["path"]: k for k, rec in lib["films"].items() for f in rec["files"]}


def rekey(lib: dict) -> None:
    """Re-file every record under its IMDb id (when it has one), merging records
    that turn out to be the same film (files joined, manual fields kept)."""
    out: dict = {}
    for key, rec in lib["films"].items():
        k = rec.get("imdb_id") or key
        if k in out:
            into = out[k]
            have = {f["path"] for f in into["files"]}
            into["files"] += [f for f in rec["files"] if f["path"] not in have]
            for name, val in (rec.get("manual") or {}).items():
                into.setdefault("manual", {}).setdefault(name, val)
        else:
            out[k] = rec
    saved = lib.get("manual_by_id", {})
    for k, rec in out.items():
        if k in saved:                    # a film that came back under a new folder
            for name, val in saved.pop(k).items():
                rec.setdefault("manual", {}).setdefault(name, val)
    lib["films"] = out


def rewrite_library_paths(lib: dict, src: str, dest: str) -> None:
    """Point files at a moved item: whole path components only (Alien is not Aliens)."""
    for rec in lib["films"].values():
        for f in rec["files"]:
            p = f["path"]
            if p == src:
                f["path"] = dest
            elif p.startswith(src + "/"):
                f["path"] = dest + p[len(src):]


def remove_library_paths(lib: dict, gone: str) -> None:
    """Forget the files under a deleted item; a film left with no file is dropped."""
    for key in list(lib["films"]):
        rec = lib["films"][key]
        rec["files"] = [f for f in rec["files"]
                        if f["path"] != gone and not f["path"].startswith(gone + "/")]
        if not rec["files"]:
            del lib["films"][key]


def override_match(ov: dict) -> dict:
    """The part of an overrides.csv row that decides the match (for change detection)."""
    return {k: (ov.get(k) or "").strip() for k in ("title", "year", "imdb_id")
            if (ov.get(k) or "").strip()}


def override_for(overrides: dict, path: str, filename: str) -> dict:
    return overrides.get(Path(path).parent.name) or overrides.get(filename) or {}


def override_sets_match(overrides: dict, paths: list[str], unit_name: str) -> bool:
    """True when an overrides.csv row for the release folder or a file sets title, year or imdb_id."""
    return bool(any(override_match(override_for(overrides, p, Path(p).name)) for p in paths)
                or override_match(overrides.get(unit_name) or {}))


def migrate_csv(workdir: Path) -> dict:
    """Build the library from films_enriched.csv, overrides.csv and the caches.
    No online lookups: genres of the other sources and Metacritic come from the
    caches already on disk."""
    src = workdir / "films_enriched.csv"
    if not src.exists():
        sys.exit(f"error: {src} is missing; nothing to migrate")
    rows = list(csv.DictReader(src.open()))
    overrides = load_overrides(workdir / "overrides.csv")
    omdb_by = {}
    for ck, d in load_cache(workdir / "omdb_cache.json").items():
        if isinstance(d, dict) and d.get("Response") != "False" and d.get("imdbID"):
            if ck.startswith("id|") or d["imdbID"] not in omdb_by:
                omdb_by[d["imdbID"]] = d
    tmdb_by = {}
    for raw in load_cache(workdir / "tmdb_cache.json").values():
        iid = (raw.get("external_ids") or {}).get("imdb_id") if raw else ""
        if iid:
            tmdb_by[iid] = reconcile_genres(g.get("name", "") for g in raw.get("genres") or [])
    tvdb_by = {}
    for raw in load_cache(workdir / "tvdb_cache.json").values():
        iid = tvdb_imdb_id(raw) if raw else ""
        if iid:
            tvdb_by[iid] = reconcile_genres(g.get("name", "") for g in raw.get("genres") or [])
    films: dict = {}
    for r in rows:
        imdb = (r.get("imdb_id") or "").strip()
        key = imdb or fallback_key(r["path"])
        f = {"path": r["path"], "filename": r["filename"], "title": r["title"], "year": r["year"]}
        if key in films:
            films[key]["files"].append(f)
            continue
        rec = new_record(r["path"], r["filename"], r["title"], r["year"])
        apply_result(rec, r)
        rec["franchise"] = r.get("franchise", "")
        rec["superhero"] = (r.get("superhero") or "").strip() == "1"
        rec["override"] = override_match(override_for(overrides, r["path"], r["filename"]))
        if imdb:
            od = omdb_by.get(imdb)
            if od:
                rec["metacritic"] = extract_metacritic(od)
                names = reconcile_genres(split_genres(od.get("Genre") or ""))
                if names:
                    rec["genres"].setdefault("omdb", names)
            if tmdb_by.get(imdb):
                rec["genres"].setdefault("tmdb", tmdb_by[imdb])
            if tvdb_by.get(imdb):
                rec["genres"].setdefault("tvdb", tvdb_by[imdb])
        films[key] = rec
    return {"version": LIBRARY_VERSION, "films": films}


def cmd_migrate(args) -> None:
    workdir = workdir_of(args)
    out = workdir / LIBRARY_FILE
    if out.exists() and not args.force:
        sys.exit(f"error: {out} already exists; pass --force to rebuild it from the CSVs "
                 f"(manual fields and decisions in it would be lost)")
    lib = migrate_csv(workdir)
    save_library(workdir, lib)
    files = sum(len(r["files"]) for r in lib["films"].values())
    keyed = sum(1 for k in lib["films"] if not k.startswith("x:"))
    print(f"wrote {out}: {len(lib['films'])} films ({keyed} keyed by IMDb id), {files} files")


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
    never hangs; library.json is only written after a complete walk."""
    while True:
        time.sleep(5)
        if _SCAN_WATCH["t"] and time.monotonic() - _SCAN_WATCH["t"] > SCAN_DIR_DEADLINE:
            sys.stderr.write(f"error: listing {_SCAN_WATCH['path']} did not finish in "
                             f"{SCAN_DIR_DEADLINE}s (share stalled?); scan aborted, "
                             f"library.json not written\n")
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
        sys.exit(f"error: cannot list {path}: {exc}; scan aborted, library.json not written")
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
    lib = load_library(workdir, create=True)
    # Carry existing parses forward by video path so enrich cache keys and
    # overrides keep matching the films already looked up.
    known: dict[str, tuple[str, str]] = {
        f["path"]: (f["title"], f["year"]) for rec in lib["films"].values() for f in rec["files"]}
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
                 f"share looks empty or partly unreachable; library.json not written")
    # Merge into the library: a film keeps its record by path; a folder moved
    # outside the script (same folder and file name) is re-pathed, not re-added;
    # a new folder gets a record; a path under this root that is gone is dropped.
    seen, index = {r["path"] for r in rows}, path_index(lib)
    excl = str(dest) if dest else None
    orphans = [(k, f) for k, rec in lib["films"].items() for f in rec["files"]
               if f["path"].startswith(prefix) and f["path"] not in seen
               and not (excl and (f["path"] == excl or f["path"].startswith(excl + "/")))]
    added = adopted = 0
    for r in rows:
        if r["path"] in index:
            continue
        same = next((o for o in orphans if Path(o[1]["path"]).name == r["filename"]
                     and Path(o[1]["path"]).parent.name == Path(r["path"]).parent.name), None)
        if same:
            orphans.remove(same)
            same[1]["path"] = r["path"]
            adopted += 1
        else:
            lib["films"][fallback_key(r["path"], lib["films"])] = new_record(
                r["path"], r["filename"], r["title"], r["year"])
            added += 1
        index[r["path"]] = ""
    for k, f in orphans:
        lib["films"][k]["files"].remove(f)
        if not lib["films"][k]["files"]:
            gone = lib["films"].pop(k)
            if gone.get("manual") and gone.get("imdb_id"):   # remembered by IMDb id
                lib.setdefault("manual_by_id", {})[gone["imdb_id"]] = gone["manual"]
    save_library(workdir, lib)
    out = workdir / LIBRARY_FILE
    with (workdir / "scan_review.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["folder", "reason"])
        w.writerows(review)
    if extras:
        print(f"{len(extras)} sample/extras items skipped (listed in scan_review.csv)")
    print(f"scanned {len(rows)} video files in {len(folders)} folders under {root} "
          f"({skipped} unparsed) in {time.monotonic() - t0:.1f}s; {added} new, {adopted} re-pathed, "
          f"{len(orphans)} gone\nwrote {out}")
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


def extract_metacritic(data: dict):
    """Metacritic score (0-100) from an OMDb response, or None."""
    for r in data.get("Ratings", []):
        if r.get("Source") == "Metacritic":
            num = re.match(r"\d+", r.get("Value", "") or "")
            return int(num.group()) if num else None
    m = data.get("Metascore") or ""
    return int(m) if m.isdigit() else None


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
                "imdb_rating": "", "imdb_votes": "", "rt_rating": "", "metacritic": "",
                "main_genre": "", "genres": "", "source": ""}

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
                imdb_rating="", imdb_votes="", rt_rating="", genres=(), metacritic="") -> dict:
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
        "metacritic": "" if metacritic is None else metacritic,
        "main_genre": pick_genre(genres),
        "genres": ", ".join(genres),
    }


def omdb_record(data: dict) -> dict:
    """Normalize a positive OMDb response into the shared record shape."""
    imdb, rt, genres = extract(data)
    return make_record("omdb", data.get("Title", ""), data.get("Year", ""),
                       data.get("imdbID", ""), data.get("Type", ""), imdb,
                       data.get("imdbVotes", ""), rt, genres, extract_metacritic(data))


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
    lib = load_library(workdir)
    overrides = load_overrides(workdir / "overrides.csv")
    if args.refresh:
        for rec in lib["films"].values():
            if rec.get("status") != "tv":
                rec["refresh"] = True
    # Only a film with no match yet, a refresh flag, or a changed overrides.csv row is looked up.
    films = []
    for key, rec in lib["films"].items():
        f0 = rec["files"][0]
        if (rec.get("status") in RESOLVED and not rec.get("refresh")
                and override_match(override_for(overrides, f0["path"], f0["filename"]))
                == (rec.get("override") or {})):
            continue
        films.append({"path": f0["path"], "filename": f0["filename"], "title": f0["title"],
                      "year": f0["year"], "key": key})
    if not films:
        print(f"nothing to look up: all {len(lib['films'])} films have a record")
        return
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
    for row in out_rows:
        rec = lib["films"][row["key"]]
        if rec.get("status") in RESOLVED and row["status"] not in RESOLVED:
            continue          # a refresh that found nothing (or was blocked) keeps the old match
        apply_result(rec, row)
        rec["override"] = override_match(override_for(overrides, row["path"], row["filename"]))
        rec.pop("refresh", None)
    rekey(lib)
    save_library(workdir, lib)
    matched = sum(1 for r in out_rows if r["status"] == "matched")
    print(f"{matched}/{len(out_rows)} matched, {lookups} new OMDb lookups this run\n"
          f"wrote {workdir / LIBRARY_FILE}")


# ------------------------------------------------------------------------- report

# The purge list lives in this repo, as Markdown the operator edits. Every
# candidate is a checkbox line; a ticked line (`- [x]`) means keep and is
# remembered in library.json; an unticked one is what `purge` deletes. Each line
# ends with the film's path in backticks, relative to the root named in the
# header; purge reads only those paths.
PURGE_LIST = Path(__file__).resolve().parent / "purge.md"
PURGE_ROOT = re.compile(r"^Paths are relative to `([^`]+)`")
PURGE_ITEM = re.compile(r"^\s*[-*+]\s+(?:\[([ xX])\]\s+)?(.+?)\s*$")
PURGE_PATH = re.compile(r"`([^`]+)`\s*$")
ADD_SECTION, KEPT_SECTION = "add to purge", "kept"


def home_short(p: Path) -> str:
    """p with the home folder written as ~ (keeps the user's name out of the list)."""
    try:
        return "~/" + str(p.relative_to(Path.home()))
    except ValueError:
        return str(p)


def purge_line(r: dict, root: Path, box: str) -> str:
    rt = f"{r['rt_rating']}%" if r.get("rt_rating") else "-"
    rel = Path(r["path"]).relative_to(root)
    return (f"- [{box}] {r.get('matched_title') or r['title']} ({r.get('matched_year') or r['year']})"
            f" — IMDb {r.get('imdb_rating') or '-'}, RT {rt} — `{rel}`")


def _by_title(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: ((r.get("matched_title") or r["title"]).lower(),
                                       r.get("matched_year") or ""))


def write_purge_list(path: Path, to_purge: list[dict], added: list[dict], kept: list[dict],
                     pending: list[dict], root: Path) -> None:
    """Write the purge list: candidates by genre, films added by the operator, the
    (empty) Add to purge section, then the Kept films. All but Kept are unticked."""
    by_genre: dict[str, list[dict]] = {}
    for r in to_purge:
        by_genre.setdefault(r.get("main_genre") or "Other", []).append(r)
    lines = ["# Purge list", "",
             "Films `purge` will permanently delete: every unticked `- [ ]` line below.",
             "**Tick a film (`- [x]`) to keep it.** Re-running `report` rewrites this file but",
             "remembers every tick (in `library.json`, by IMDb id) and lists kept films under Kept.",
             "Untick a film under Kept to make it a candidate again.", "",
             f"Paths are relative to `{home_short(root)}`.", "",
             "Run `uv run nas_media_cleanup.py purge --source <root>` (dry run), then add `--apply`.",
             "", f"{len(to_purge) + len(added)} to purge, {len(kept)} kept.", ""]
    for genre in sorted(by_genre):
        lines += [f"## {genre} ({len(by_genre[genre])})", ""]
        lines += [purge_line(r, root, " ") for r in _by_title(by_genre[genre])]
        lines.append("")
    if added:
        lines += [f"## Added by you ({len(added)})", ""]
        lines += [purge_line(r, root, " ") for r in _by_title(added)]
        lines.append("")
    lines += ["## Add to purge", "",
              "To purge a film the rating rule did not pick, add a line here with its name or its",
              "path (in backticks, relative to the root above), e.g. `- [ ] Some Film (2001)`.",
              "The next `report` records it and moves it to Added by you; a line it cannot",
              "match stays here.", ""]
    for it in pending:
        lines.append(f"- [{'x' if it['checked'] else ' '}] {it['text']}")
    if pending:
        lines.append("")
    lines += [f"## Kept ({len(kept)})", ""]
    lines += [purge_line(r, root, "x") for r in _by_title(kept)]
    if kept:
        lines.append("")
    path.write_text("\n".join(lines))


def parse_purge_list(path: Path) -> tuple[Path | None, list[dict]]:
    """(root from the header, every checkbox line as {checked, rel, text, section}).
    A line without a checkbox (the older format) counts as unticked."""
    root, items, section = None, [], ""
    for line in path.read_text().splitlines():
        if m := PURGE_ROOT.match(line):
            root = Path(m.group(1)).expanduser()
        elif line.startswith("## "):
            section = re.sub(r"\s*\(\d+\)\s*$", "", line[3:]).strip().lower()
        elif m := PURGE_ITEM.match(line):
            pm = PURGE_PATH.search(m.group(2))
            items.append({"checked": (m.group(1) or "").lower() == "x",
                          "rel": pm.group(1) if pm else "", "text": m.group(2),
                          "section": section})
    return root, items


def read_purge_list(path: Path) -> tuple[Path | None, list[str]]:
    """(root from the header, relative paths of the films left unticked)."""
    root, items = parse_purge_list(path)
    return root, [i["rel"] for i in items if i["rel"] and not i["checked"]]


def rewrite_purge_list(path: Path, src: str, dest: str) -> None:
    """Point purge.md at a moved item, as rewrite_paths does for the CSVs."""
    if not path.exists():
        return
    root, _ = parse_purge_list(path)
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


def keys_for_path(idx: dict[str, str], root: Path, rel: str) -> set[str]:
    p = Path(rel).expanduser()
    s = str(p if p.is_absolute() else root / p)
    return {k for path, k in idx.items() if path == s or path.startswith(s + "/")}


def keys_for_name(rows: list[dict], text: str) -> set[str]:
    """Library keys of the film a hand-typed 'Title' or 'Title (Year)' names."""
    text = re.split(r"\s+—\s+", text)[0].strip().strip("`")
    m = re.match(r"^(.*?)\s*\(((?:19|20)\d{2})\)$", text)
    name, year = (m.group(1), m.group(2)) if m else (text, "")
    want = _norm_title(name)
    if not want:
        return set()
    return {r["key"] for r in rows
            if want in (_norm_title(r["matched_title"]), _norm_title(r["title"]),
                        _norm_title(Path(r["path"]).parent.name))
            and (not year or year in (r["matched_year"], r["year"]))}


def sync_purge_decisions(lib: dict, items: list[dict], root: Path) -> list[dict]:
    """Record the operator's ticks and additions from purge.md in the library.

    A ticked line is a keep decision; an unticked line under Add to purge is a
    purge decision; an unticked line under Kept clears the keep. Returns the
    lines that matched no film (they are written back, not lost)."""
    idx, rows, pending = path_index(lib), library_rows(lib), []
    for it in items:
        if it["rel"]:
            keys = keys_for_path(idx, root, it["rel"])
        elif it["section"] == ADD_SECTION:
            keys = keys_for_name(rows, it["text"])
        else:
            keys = set()
        if not keys or (not it["rel"] and len(keys) > 1):
            why = "ambiguous name" if len(keys) > 1 else "no such film in the library"
            print(f"  not recorded ({why}): {it['text']}", file=sys.stderr)
            pending.append(it)
            continue
        for k in keys:
            man = lib["films"][k].setdefault("manual", {})
            if it["checked"]:
                man["decision"] = "keep"
            elif it["section"] == ADD_SECTION:
                man["decision"] = "purge"
            elif it["section"] == KEPT_SECTION and man.get("decision") == "keep":
                del man["decision"]
    return pending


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
    lib = load_library(workdir)
    if not lib["films"]:
        sys.exit("error: library.json is empty - run scan/enrich first")
    root = Path(os.path.commonpath([f["path"] for r in lib["films"].values() for f in r["files"]]))
    pending = []
    if PURGE_LIST.exists():
        # Take the operator's ticks and additions from the existing list first.
        list_root, items = parse_purge_list(PURGE_LIST)
        pending = sync_purge_decisions(lib, items, list_root or root)
        save_library(workdir, lib)
    rows = library_rows(lib)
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
    listed = {r["path"] for r in drop}
    to_purge = [r for r in drop if r["decision"] != "keep"]
    added = [r for r in rows if r["decision"] == "purge" and r["path"] not in listed]
    kept = [r for r in rows if r["decision"] == "keep"]
    write_purge_list(PURGE_LIST, to_purge, added, kept, pending, root)
    unmatched = [r for r in rows if r["status"] == "not_found"]
    # A provider matched the film but had no genre for it, so it stays in _Unknown/.
    # Surface it here too, or a resolved-but-genre-less film is invisible everywhere.
    no_genre = [r for r in rows if r["status"] == "no_genre"]
    print(f"{len(drop)} low-rated candidates (IMDb <= 5 or RT < 60%, unless IMDb >= 7): "
          f"{len(to_purge)} to purge, {len(listed & {r['path'] for r in kept})} kept "
          f"-> {PURGE_LIST}")
    print(f"{len(added)} films added by you to purge, {len(kept)} kept in all, "
          f"{len(pending)} lines not matched")
    print(f"{len(held)} low-rated films held back as part of a collection "
          f"-> {workdir / 'low_rated_collections.csv'}")
    print(f"{len(unmatched)} films not found on OMDb, {len(no_genre)} matched without a genre")
    if (unmatched or no_genre) and args.list_unmatched:
        for r in unmatched + no_genre:
            print(f"  ? {r['filename']}")


def cmd_summary(args) -> None:
    workdir = workdir_of(args)
    rows = library_rows(load_library(workdir))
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
    lib = load_library(workdir)
    if not lib["films"]:
        sys.exit("error: library.json is empty - run scan/enrich first")
    overrides = load_overrides(workdir / "overrides.csv")
    cache_path = workdir / "wikidata_franchise_cache.json"
    cache = load_cache(cache_path)
    session = build_session()
    imdb_ids = [r["imdb_id"] for r in lib["films"].values() if r.get("imdb_id")]
    try:
        fetch_franchises(session, imdb_ids, cache)
    except requests.RequestException as exc:
        sys.exit(f"error: wikidata lookup failed: {exc}\n"
                 "  nothing written; rerun when Wikidata is reachable")
    save_cache(cache_path, cache)
    with_franchise = superheroes = 0
    for rec in lib["films"].values():
        imdb = rec.get("imdb_id", "")
        f0 = rec["files"][0]
        franchise, hero = franchise_of(cache.get(imdb, {}), rec.get("title") or f0["title"])
        if imdb in NOT_SUPERHERO:     # Wikidata mis-tags these; keep them out
            hero = ""
        ov = override_for(overrides, f0["path"], f0["filename"])
        if (ov.get("franchise") or "").strip():
            franchise = ov["franchise"].strip()
        rec["franchise"], rec["superhero"] = franchise, bool(hero)
        with_franchise += bool(franchise)
        superheroes += bool(hero)
    save_library(workdir, lib)
    print(f"{len(lib['films'])} films, {with_franchise} with a franchise, {superheroes} superhero, "
          f"{len(imdb_ids)} with an IMDb id\nwrote {workdir / LIBRARY_FILE}")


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


def franchise_folder_names(rows: list[dict]) -> set[str]:
    """Lower-cased folder names a series can have: such a folder is not a film's own."""
    names = set()
    for r in rows:
        fr = (r.get("franchise") or "").strip()
        if fr:
            names.update({fr.lower(), clean_series(fr).lower(),
                          safe_name(fr).lower(), safe_name(clean_series(fr)).lower()})
    return names


def cmd_move(args) -> None:
    workdir = workdir_of(args)
    lib = load_library(workdir)
    rows = library_rows(lib)
    if not rows:
        sys.exit("error: library.json is empty - run scan/enrich first")
    root = (Path(args.source).expanduser() if args.source
            else Path(os.path.commonpath([r["path"] for r in rows])))
    dest_root = Path(args.dest).expanduser()
    series_genre = series_genres(rows)
    by_folder, nested = index_rows(rows)
    franchise_names = franchise_folder_names(rows)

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
    try:
        for m in moves:
            src, dest = Path(m["src"]), Path(m["dest"])
            if not src.exists():
                print(f"  skip (missing): {src}", file=sys.stderr)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
            done += 1
            rewrite_library_paths(lib, m["src"], m["dest"])
            for name in ("low_rated.csv", "low_rated_collections.csv"):
                rewrite_paths(workdir / name, m["src"], m["dest"])
            rewrite_purge_list(PURGE_LIST, m["src"], m["dest"])
    finally:
        save_library(workdir, lib)      # the library always follows what was moved
    print(f"moved {done} items into {dest_root}")


# -------------------------------------------------------------------------- rename

RENAME_LOG = "renames.csv"
RENAME_LOG_FIELDS = ["renamed_at", "action", "src", "dest", "imdb_id"]
RENAME_REPORT = "rename_report.csv"
RENAME_REPORT_FIELDS = ["status", "reason", "src", "dest", "title", "year", "imdb_id"]
BAD_FOLDER_CHARS = re.compile(r'[\\*?"<>|:/\x00-\x1f]')
# Audit history stays as written; the rename's own files are not path records.
RENAME_KEEP_CSVS = {"purged.csv", "dedupe_report.csv", RENAME_LOG, RENAME_REPORT}


def fs_clean(name: str) -> str:
    """Folder-safe form of a title, close to the Plex `Title (Year)` convention.

    Rules: a colon or slash (with the spaces around it) becomes " - "; runs of
    spaces collapse; trailing dots and spaces go. Everything else, including
    punctuation such as "Se7en" or "Mr. & Mrs.", is kept as is. A name that still
    holds \\ * ? " < > | or a control character after this is not renamed
    (`skip-chars`) rather than changed further.
    """
    name = re.sub(r"\s*[:/]\s*", " - ", name)
    return re.sub(r"\s+", " ", name).strip().rstrip(". ")


_PART_RE = re.compile(r"(?i)\b(?:part|pt)[\s._-]*0*(\d+)\b")


def part_number(folder_name: str) -> str | None:
    """N of a Part N / Pt N / Part.N / Part01 in a release folder name, else None."""
    m = _PART_RE.search(folder_name)
    return m.group(1) if m else None


def rename_target(row: dict, trusted: bool = False, folder_name: str = "") -> tuple[str | None, str]:
    """(new folder name, "") for a confident movie match, else (None, reason).

    `trusted`: an overrides.csv row sets the match, so the doubt check is skipped.
    A part number in `folder_name` (trusted, or a title that fits it) gives "Title (Year) - Part N"."""
    if row.get("status") == "tv":
        return None, "skip-tv"
    if row.get("status") not in ("matched", "no_genre"):
        return None, "skip-no-match"
    title, year = (row.get("matched_title") or "").strip(), (row.get("matched_year") or "").strip()
    if not title or not re.fullmatch(r"\d{4}", year):
        return None, "skip-no-match"
    if not trusted and match_doubt(row):
        return None, "skip-doubt"
    part = part_number(folder_name)
    if part and not trusted and not title_fits(folder_name, title):
        part = None                             # a doubtful match keeps its plain name, so collisions still show
    if part and part_number(title) == part:     # the title already says it (Deathly Hallows: Part 1)
        part = None
    name = fs_clean(f"{title} ({year})" + (f" - Part {part}" if part else ""))
    if BAD_FOLDER_CHARS.search(name):
        return None, "skip-chars"
    return name, ""


def nfc(s: str) -> str:
    """Unicode NFC form, so a decomposed (NFD) share name equals its composed spelling."""
    return unicodedata.normalize("NFC", s)


def name_present(path: Path) -> bool:
    """True when the parent folder holds an entry named exactly like `path` (case
    matters; Unicode NFC/NFD forms count as the same name).

    On a case-insensitive share os.path.exists still finds the old spelling after a
    case-only rename; the listing does not."""
    want = unicodedata.normalize("NFC", path.name)
    try:
        return any(unicodedata.normalize("NFC", n) == want for n in os.listdir(path.parent))
    except OSError:
        return False


def title_words(text: str) -> set[str]:
    """Lower-case, accent-free word set of a title.

    Apostrophes are dropped (Don't = Dont); other punctuation splits words."""
    flat = unicodedata.normalize("NFKD", text)
    flat = "".join(c for c in flat if not unicodedata.combining(c)).lower()
    flat = re.sub("['\u2019\u2018`]", "", flat)
    return set(re.findall(r"[a-z0-9]+", flat))


def title_fits(folder_name: str, title: str) -> bool:
    """True when the title parsed from a folder name has the same words as `title`.

    Both directions: an extra word on either side is no fit. An empty parsed
    title is no fit."""
    words = title_words(parse_name(folder_name)[0])
    return bool(words) and words == title_words(title)


_ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
          "viii": "8", "ix": "9", "x": "10"}
_MATCHED_SKIP = {"the", "a", "an", "and", "of", "part"}


def fold_numbers(words: set[str]) -> set[str]:
    """Roman numerals ii-x become the digits 2-10, so Rocky II = Rocky 2."""
    return {_ROMAN.get(w, w) for w in words}


def title_doubt(row: dict, folder_name: str) -> str:
    """Why a matched title looks wrong for its own folder name, else ''.

    One direction only: fires when the matched title has a word the title parsed
    from the folder name lacks, whatever the years say. the/a/an/and/of/part are
    ignored on the matched side and roman numerals ii-x equal digits 2-10. Extra
    words in the folder name do not fire it. An empty parsed folder title does."""
    title = (row.get("matched_title") or "").strip()
    if not title:
        return ""
    folder = fold_numbers(title_words(parse_name(folder_name)[0]))
    matched = fold_numbers(title_words(title) - _MATCHED_SKIP)
    if not matched:
        return ""
    if folder and not matched - folder:
        return ""
    return f"{folder_name} -> {title}"


def plan_renames(rows: list[dict], root: Path, logged: set[tuple[str, str]],
                 overrides: dict | None = None) -> list[dict]:
    """One plan row per film unit: status rename | ok | repair | skip-*.

    `repair` is a folder this tool already renamed (its log row is in `logged`)
    whose records were not updated before a stop; only the records follow."""
    by_folder, nested = index_rows(rows)
    franchise_names = franchise_folder_names(rows)
    units: dict[Path, dict] = {}
    for r in rows:
        video = Path(r["path"])
        unit = unit_of(video, root, by_folder, nested)
        units.setdefault(unit, {"row": r, "folder": unit != video})
    plan = []
    for unit, u in units.items():
        r = u["row"]
        rec = {"status": "", "reason": "", "src": str(unit), "dest": "",
               "title": r.get("matched_title", ""), "year": r.get("matched_year", ""),
               "imdb_id": r.get("imdb_id", "")}
        if r.get("status") == "tv" or is_tv(unit):
            rec["status"] = "skip-tv"
        elif not u["folder"] or unit.name.lower() in franchise_names:
            rec["status"] = "skip-not-a-release-folder"
        else:
            ovs = overrides or {}
            trusted = override_sets_match(ovs, [r["path"]], unit.name)
            name, why = rename_target(r, trusted, unit.name)
            if name is None:
                rec["status"] = why
            elif not trusted and (doubt := title_doubt(r, unit.name)):
                rec["status"], rec["reason"] = "skip-doubtful-title", doubt
            else:
                rec["dest"] = str(unit.parent / name)
                rec["status"] = "ok" if nfc(unit.name) == nfc(name) else "rename"
        plan.append(rec)
    # Collisions: two units wanting one name (case-insensitive, as the share is), or
    # a target that is already another folder on disk.
    wanted: dict[tuple[str, str], int] = {}
    for p in plan:
        if p["status"] in ("rename", "ok"):
            k = (str(Path(p["dest"]).parent), Path(p["dest"]).name.lower())
            wanted[k] = wanted.get(k, 0) + 1
    for p in plan:
        if p["status"] != "rename":
            continue
        src, dest = Path(p["src"]), Path(p["dest"])
        if wanted[(str(dest.parent), dest.name.lower())] > 1:
            p["status"], p["reason"] = "skip-collision", "another film gets the same name"
        elif not name_present(src):
            if (p["src"], p["dest"]) in logged and name_present(dest):
                p["status"] = "repair"          # renamed on disk, records not yet updated
            else:
                p["status"], p["reason"] = "skip-missing", "old name gone; not renamed by this tool"
        elif dest.exists() and not os.path.samefile(src, dest):
            p["status"], p["reason"] = "skip-collision", "target folder already exists"
    return plan


def rename_folder(src: Path, dest: Path) -> None:
    """Rename a folder in place; a case-only change goes through a temporary name."""
    if src.name.lower() == dest.name.lower():
        tmp = src.with_name(f".rename-{os.getpid()}-{src.name}")
        os.rename(src, tmp)
        try:
            os.rename(tmp, dest)
        except OSError:
            os.rename(tmp, src)
            raise
    else:
        os.rename(src, dest)


def rewrite_overrides(path: Path, lib: dict, old: str, new: str) -> None:
    """Follow a folder rename in overrides.csv, which keys on the folder name.

    The `name` cell old -> new, unless another folder still carries the old name
    (then the row is copied). The file is untouched when nothing matches."""
    if not path.exists():
        return
    # Edited line by line so only the name cell changes: the file's other bytes
    # (quoting, per-row line endings) stay as the operator left them.
    lines = path.read_text(newline="").splitlines(keepends=True)

    def split_name(line: str) -> tuple[str, str]:
        """(first cell, the rest of the line from the comma on)."""
        if line.startswith('"'):
            i = 1
            while i < len(line):
                if line[i] == '"':
                    if line[i + 1:i + 2] == '"':
                        i += 2
                        continue
                    break
                i += 1
            return line[1:i].replace('""', '"'), line[i + 1:]
        i = line.find(",")
        return (line[:i], line[i:]) if i >= 0 else (line.rstrip("\r\n"), line[len(line.rstrip("\r\n")):])

    def cell(text: str) -> str:
        return '"' + text.replace('"', '""') + '"' if re.search(r'[,"\r\n]', text) else text

    cells = [split_name(l) for l in lines[1:]]
    if not any(c[0].strip() == old for c in cells):
        return
    shared = any(Path(f["path"]).parent.name == old
                 for rec in lib["films"].values() for f in rec["files"])
    has_new = any(c[0].strip() == new for c in cells)
    out = lines[:1]
    for line, (name, rest) in zip(lines[1:], cells):
        if name.strip() != old:
            out.append(line)
        elif shared:
            out.append(line)
            if not has_new:
                out.append(cell(new) + (rest if rest.endswith("\n") else rest + "\n"))
                has_new = True
        elif not has_new:
            out.append(cell(new) + rest)
            has_new = True
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(out), newline="")
    tmp.replace(path)


def follow_rename(workdir: Path, lib: dict, src: str, dest: str) -> None:
    """Point every path record at a renamed folder (src -> dest)."""
    rewrite_library_paths(lib, src, dest)
    for csv_path in sorted(workdir.glob("*.csv")):
        if csv_path.name in RENAME_KEEP_CSVS or csv_path.name.startswith("moves.applied"):
            continue
        rewrite_paths(csv_path, src, dest)
    rewrite_purge_list(PURGE_LIST, src, dest)
    rewrite_overrides(workdir / "overrides.csv", lib, Path(src).name, Path(dest).name)
    save_library(workdir, lib)


def read_rename_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="") as fh:
        return list(csv.DictReader(fh))


def log_rename(workdir: Path, action: str, src: str, dest: str, imdb_id: str) -> None:
    log = workdir / RENAME_LOG
    new = not log.exists()
    with log.open("a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=RENAME_LOG_FIELDS)
        if new:
            w.writeheader()
        w.writerow({"renamed_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "action": action,
                    "src": src, "dest": dest, "imdb_id": imdb_id})
        fh.flush()
        os.fsync(fh.fileno())


def cmd_rename(args) -> None:
    """Rename release folders to `Title (Year)`, from the film's record in library.json.

    Dry run unless --apply. Only a folder that is one film's release folder is
    renamed (the same unit move uses); loose files, folders of several films,
    episodes, and films without a confident match are listed, not touched.
    Writes rename_report.csv, and renames.csv logs every rename (append-only).
    --undo LOG reverses the renames in that log, newest first."""
    workdir = workdir_of(args)
    lib = load_library(workdir)
    if args.undo:
        return undo_renames(args, workdir, lib)
    rows = library_rows(lib)
    if not rows:
        sys.exit("error: library.json is empty - run scan/enrich first")
    root = (Path(args.source).expanduser() if args.source
            else Path(os.path.commonpath([r["path"] for r in rows])))
    plan = plan_renames(rows, root, {(r["src"], r["dest"]) for r in read_rename_log(workdir / RENAME_LOG)
                                     if r.get("action") == "rename"},
                        load_overrides(workdir / "overrides.csv"))
    write_csv(workdir / RENAME_REPORT, plan, RENAME_REPORT_FIELDS)
    counts: dict[str, int] = {}
    for p in plan:
        counts[p["status"]] = counts.get(p["status"], 0) + 1
    todo = [p for p in plan if p["status"] in ("rename", "repair")]
    for p in todo:
        print(f"  {Path(p['src']).name}  ->  {Path(p['dest']).name}"
              + ("   (already renamed on disk; records only)" if p["status"] == "repair" else ""))
    print(f"to rename: {counts.get('rename', 0)}   records only: {counts.get('repair', 0)}   "
          f"already correct: {counts.get('ok', 0)}")
    skipped = [p for p in plan if p["status"].startswith("skip-")]
    for reason in sorted({p["status"] for p in skipped}):
        group = [p for p in skipped if p["status"] == reason]
        print(f"{reason}: {len(group)}")
        for p in group:
            print(f"  {p['src']}" + (f"  [{p['reason']}]" if p["reason"] else ""))
    print(f"wrote {workdir / RENAME_REPORT}")
    if not args.apply:
        print("dry run; re-run with --apply to rename")
        return
    done = 0
    for p in todo:
        src, dest = Path(p["src"]), Path(p["dest"])
        if p["status"] == "rename":
            try:
                rename_folder(src, dest)
            except OSError as e:
                print(f"  failed: {src}: {e}", file=sys.stderr)
                continue
            log_rename(workdir, "rename", p["src"], p["dest"], p["imdb_id"])
            done += 1
        follow_rename(workdir, lib, p["src"], p["dest"])
    print(f"renamed {done} folders")


def undo_renames(args, workdir: Path, lib: dict) -> None:
    log = Path(args.undo).expanduser()
    if not log.exists():
        sys.exit(f"error: {log} is missing")
    entries = [r for r in read_rename_log(log) if r.get("action") == "rename"]
    done = 0
    for r in reversed(entries):
        src, dest = Path(r["src"]), Path(r["dest"])
        if not name_present(dest):
            print(f"  skip (not on disk, or already undone): {dest}")
            continue
        if name_present(src):
            print(f"  skip (old name is taken): {src}")
            continue
        print(f"  {dest.name}  ->  {src.name}")
        if not args.apply:
            continue
        try:
            rename_folder(dest, src)
        except OSError as e:
            print(f"  failed: {dest}: {e}", file=sys.stderr)
            continue
        log_rename(workdir, "undo", r["dest"], r["src"], r.get("imdb_id", ""))
        follow_rename(workdir, lib, r["dest"], r["src"])
        done += 1
    print(f"undone {done} folders" if args.apply else "dry run; re-run with --apply to undo")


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


def delete_unit(u: str, r: dict, lib: dict, workdir: Path) -> bool:
    """Delete one film unit (folder or file), audit it in purged.csv and drop its
    paths from the library. False when it is already gone."""
    p = Path(u)
    if not p.exists():
        print(f"  skip (missing): {u}", file=sys.stderr)
        return False
    if p.is_dir():
        shutil.rmtree(p)
    else:
        p.unlink()
    append_audit(workdir / "purged.csv", {
        "purged_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "path": u,
        "title": r.get("matched_title", ""), "year": r.get("matched_year", ""),
        "imdb_rating": r.get("imdb_rating", ""), "rt_rating": r.get("rt_rating", ""),
        "genre": r.get("main_genre", "")})
    remove_library_paths(lib, u)
    print(f"  deleted {u}")
    return True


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
    lib = load_library(workdir)
    all_rows = library_rows(lib)
    by_path = {r["path"]: r for r in all_rows}
    rows = [by_path.get(str(list_root / rel)) or {"path": str(list_root / rel)} for rel in rels]
    missing = [r["path"] for r in rows if not Path(r["path"]).is_file()]
    if missing:
        sys.exit(f"error: {len(missing)} listed films are not on disk (re-run scan and report): {missing[:3]}")
    # A film whose match is in doubt is never purged, unless overrides.csv names it.
    overrides = load_overrides(workdir / "overrides.csv")
    kept = []
    for r in rows:
        if r.get("decision") == "keep":
            print(f"  skipped (kept in library.json; run report to sync): {r['path']}")
            continue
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
    done = 0
    try:
        for u, r in units.items():
            if delete_unit(u, r, lib, workdir):
                done += 1
    finally:
        save_library(workdir, lib)      # the library forgets exactly what was deleted
    print(f"deleted {done} items; appended to {workdir / 'purged.csv'}")


# ------------------------------------------------------------------------- dedupe

DEDUPE_REPORT = "dedupe_report.csv"
DEDUPE_FIELDS = ["imdb_id", "title", "year", "action", "path", "resolution", "size_bytes", "reason"]
RES_TOKENS = [(2160, re.compile(r"(?<![a-z0-9])(?:2160p|4k|uhd)(?![a-z0-9])", re.I)),
              (1080, re.compile(r"(?<![a-z0-9])1080[pi](?![a-z0-9])", re.I)),
              (720, re.compile(r"(?<![a-z0-9])720p(?![a-z0-9])", re.I)),
              (480, re.compile(r"(?<![a-z0-9])(?:576p|480p|dvd|sd)(?![a-z0-9])", re.I))]
PART_OF_RELEASE = re.compile(
    r"(?<![a-z0-9])(?:part|pt)[ ._-]?\d+|(?<![a-z0-9])(?:disc|disk|cd)[ ._-]?\d+|"
    r"episode|(?<![a-z0-9])s\d{1,2}[ ._-]?e\d{1,3}(?![a-z0-9])", re.I)


def name_resolution(*names: str) -> int:
    """Highest of the resolutions named in these names (2160, 1080, 720, 480), else 0."""
    return max((res for n in names for res, rx in RES_TOKENS if rx.search(n)), default=0)


def unit_title_name(unit: Path) -> str:
    """The name a copy's film title is read from: the folder name, or a loose file's stem."""
    return unit.stem if unit.suffix.lower() in VIDEO_EXTS and not unit.is_dir() else unit.name


def remove_purge_list_paths(path: Path, gone: str) -> int:
    """Drop the purge.md lines whose backticked path is the deleted item or inside it."""
    if not path.exists():
        return 0
    root, items = parse_purge_list(path)
    if root is None:
        return 0
    try:
        rel = str(Path(gone).relative_to(root))
    except ValueError:
        return 0
    drop = {i["text"] for i in items
            if i["rel"].rstrip("/") == rel or i["rel"].startswith(rel + "/")}
    lines = path.read_text().splitlines(keepends=True)
    kept = []
    for l in lines:
        m = PURGE_ITEM.match(l.rstrip("\r\n"))
        if not (m and m.group(2) in drop):
            kept.append(l)
    if len(kept) != len(lines):
        path.write_text("".join(kept))
    return len(lines) - len(kept)


def dedupe_plan(lib: dict, root: Path, overrides: dict | None = None) -> list[dict]:
    """One report row per copy of each duplicated film, action keep | delete | list.

    A duplicate is one IMDb id whose files sit in two or more units. A film is only
    listed (nothing deleted) when anything about it is in doubt; see cmd_dedupe."""
    rows = library_rows(lib)
    by_folder, nested = index_rows(rows)
    out = []
    for key, rec in lib["films"].items():
        imdb = (rec.get("imdb_id") or "").strip()
        if not imdb:
            continue
        units: dict[Path, list[str]] = {}
        for f in rec["files"]:
            units.setdefault(unit_of(Path(f["path"]), root, by_folder, nested), []).append(f["path"])
        if len(units) < 2:
            continue
        title, year = rec.get("title", ""), rec.get("year", "")
        known = {f["path"] for f in rec["files"]}
        copies = []
        for unit, paths in sorted(units.items()):
            size, bad = 0, ""
            for p in paths:
                try:
                    size += os.stat(p).st_size
                except OSError:
                    bad = "a file of a copy cannot be read"
            names = [unit.name] + [Path(p).name for p in paths]
            copies.append({"unit": unit, "size": size, "bad": bad,
                           "trusted": override_sets_match(overrides or {}, paths, unit.name),
                           "res": name_resolution(*names), "names": names})
        why = []
        if (
            (rec.get("type") or "").lower() == "series"
            or rec.get("status") == "tv"
            or any(is_tv(c["unit"]) for c in copies)
        ):
            why.append("TV")
        if any(root.resolve() not in c["unit"].resolve().parents for c in copies):
            why.append("a copy is outside --source")
        why += sorted({c["bad"] for c in copies if c["bad"]})
        if not title or any(not title_fits(unit_title_name(c["unit"]), title)
                            for c in copies if not c["trusted"]):
            why.append("a copy's folder title does not fit the record title")
        yrs = [int(y) for c in copies if (y := parse_name(unit_title_name(c["unit"]))[1])]
        if yrs and max(yrs) - min(yrs) > 1:
            why.append("copies' folder years differ by more than 1")
        if any(PART_OF_RELEASE.search(n) for c in copies for n in c["names"]):
            why.append("a copy looks like part of a release")
        if any(not c["res"] for c in copies):
            why.append("a copy has no readable resolution")
        if not why:
            for c in copies:
                if c["unit"].is_dir() and any(
                        f.is_file() and f.suffix.lower() in VIDEO_EXTS and str(f) not in known
                        for f in c["unit"].rglob("*")):
                    why.append("a copy folder holds another video file not in the record")
                    break
        copies.sort(key=lambda c: (-c["res"], -c["size"], str(c["unit"])))
        for i, c in enumerate(copies):
            if why:
                action, reason = "list", "; ".join(why)
            elif i == 0:
                action = "keep"
                reason = ("highest resolution" if copies[1]["res"] < c["res"]
                          else "same resolution, larger size" if copies[1]["size"] < c["size"]
                          else "same resolution and size, first path")
            else:
                action = "delete"
                reason = ("lower resolution than the kept copy" if c["res"] < copies[0]["res"]
                          else "same resolution, smaller size" if c["size"] < copies[0]["size"]
                          else "same resolution and size, later path")
            out.append({"imdb_id": imdb, "title": title, "year": year, "action": action,
                        "path": str(c["unit"]), "resolution": f"{c['res']}p" if c["res"] else "",
                        "size_bytes": c["size"], "reason": reason, "_key": key})
    return out


def cmd_dedupe(args) -> None:
    """Delete the lower copy of a film held in two or more units (folders or files).

    Dry run unless --apply. Highest resolution (from the names) is kept; at equal
    resolution the larger total file size, then the first path. A film is listed
    and nothing deleted when its copies may not be one film or one release: a
    folder title that does not fit the record (unless the copy's
    overrides.csv row sets title, year or imdb_id), years more than 1 apart, a part of a
    release, no readable resolution, TV, a copy outside --source, an unreadable
    file, or a copy folder holding another video. Writes dedupe_report.csv."""
    workdir = workdir_of(args)
    lib = load_library(workdir)
    root = Path(args.source).expanduser()
    plan = dedupe_plan(lib, root, load_overrides(workdir / "overrides.csv"))
    write_csv(workdir / DEDUPE_REPORT, [{k: v for k, v in p.items() if k != "_key"} for p in plan],
              DEDUPE_FIELDS)
    films: dict[str, list[dict]] = {}
    for p in plan:
        films.setdefault(p["imdb_id"], []).append(p)
    for imdb, copies in films.items():
        print(f"{copies[0]['title']} ({copies[0]['year']}) {imdb}")
        for p in copies:
            print(f"  {p['action']:6} {p['resolution'] or '?':6} {p['size_bytes']:>12}  {p['path']}"
                  + (f"  [{p['reason']}]" if p["action"] == "list" else ""))
    dels = [p for p in plan if p["action"] == "delete"]
    print(f"duplicate films: {len(films)}   delete: {len(dels)}   "
          f"listed, not deleted: {sum(1 for c in films.values() if c[0]['action'] == 'list')}")
    print(f"wrote {workdir / DEDUPE_REPORT}")
    if not args.apply:
        print("dry run; re-run with --apply to delete")
        return
    rows_by_key = {r["key"]: r for r in library_rows(lib)}
    done = 0
    try:
        for p in dels:
            keep = next(c for c in films[p["imdb_id"]] if c["action"] == "keep")
            if delete_unit(p["path"], rows_by_key.get(p["_key"], {}), lib, workdir):
                done += 1
                remove_purge_list_paths(PURGE_LIST, p["path"])
                if Path(p["path"]).name != Path(keep["path"]).name:
                    rewrite_overrides(workdir / "overrides.csv", lib,
                                      Path(p["path"]).name, Path(keep["path"]).name)
    finally:
        save_library(workdir, lib)
    print(f"deleted {done} items; appended to {workdir / 'purged.csv'}")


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
    rows = library_rows(load_library(workdir))
    if not rows:
        sys.exit("error: library.json is empty - run scan first")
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
    global PURGE_LIST
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workdir", default=str(DEFAULT_WORKDIR),
                   help=f"where library.json, the caches and the CSV outputs live (default {DEFAULT_WORKDIR})")
    p.add_argument("--purge-list", default=str(PURGE_LIST),
                   help="the purge list report writes, purge reads, and move, dedupe and rename rewrite (default: purge.md in this repo)")
    sub = p.add_subparsers(dest="cmd", required=True)

    mg = sub.add_parser("migrate", help="build library.json from films_enriched.csv, overrides.csv and the caches")
    mg.add_argument("--force", action="store_true", help="rebuild even if library.json exists")
    mg.set_defaults(func=cmd_migrate)

    s = sub.add_parser("scan", help="list film folders -> library.json")
    s.add_argument("--source", help="folder to scan (e.g. /Volumes/video)")
    s.add_argument("--dest", help="destination root to exclude while scanning")
    s.add_argument("--mount", action="store_true", help="mount the SMB share instead of passing --source")
    s.add_argument("--host", help="SMB host for --mount (default: $NAS_SMB_HOST)")
    s.add_argument("--share", help="SMB share name for --mount (default: $NAS_SMB_SHARE)")
    s.add_argument("--subpath", help="folder inside the mounted share to scan (optional)")
    s.set_defaults(func=cmd_scan)

    e = sub.add_parser("enrich", help="resolve films with no match via OMDb, then TMDB/TVDB -> library.json")
    e.add_argument("--refresh", action="store_true", help="look every film up again (cache first)")
    e.add_argument("--apikey", help="OMDb key (default: $OMDB_API_KEY)")
    e.add_argument("--tmdb-key", default=os.environ.get("TMDB_API_KEY"),
                   help="TMDB key (default: $TMDB_API_KEY; TMDB is skipped when unset)")
    e.add_argument("--tvdb-key", default=os.environ.get("TVDB_API_KEY"),
                   help="TVDB key (default: $TVDB_API_KEY; TVDB is skipped when unset)")
    e.add_argument("--max-lookups", type=int, default=1000, help="new lookups per run (default 1000)")
    e.add_argument("--sleep", type=float, default=0.2, help="seconds between lookups")
    e.set_defaults(func=cmd_enrich)

    fr = sub.add_parser("franchise", help="tag films with their Wikidata franchise/superhero -> library.json")
    fr.set_defaults(func=cmd_franchise)

    r = sub.add_parser("report", help="low-rated list -> purge.md (+ low_rated.csv, low_rated_collections.csv)")
    r.add_argument("--list-unmatched", action="store_true", help="also print films not found on OMDb")
    r.set_defaults(func=cmd_report)

    m = sub.add_parser("move", help="move films into genre folders")
    m.add_argument("--dest", required=True, help="destination root, e.g. /Volumes/video")
    m.add_argument("--source", help="scan root (to tell loose files from per-film folders)")
    m.add_argument("--apply", action="store_true", help="actually move (default is a dry run)")
    m.set_defaults(func=cmd_move)

    rn = sub.add_parser("rename", help="rename release folders to Title (Year) from library.json")
    rn.add_argument("--source", help="scan root (to tell loose files from per-film folders)")
    rn.add_argument("--apply", action="store_true", help="actually rename (default is a dry run)")
    rn.add_argument("--undo", metavar="LOG", help="reverse the renames in this log (renames.csv), newest first")
    rn.set_defaults(func=cmd_rename)

    g = sub.add_parser("summary", help="count films per genre")
    g.set_defaults(func=cmd_summary)

    pg = sub.add_parser("purge", help="permanently delete the films listed in purge.md")
    pg.add_argument("--source", required=True, help="scan root (to tell loose files from per-film folders)")
    pg.add_argument("--apply", action="store_true", help="actually delete (default is a dry run)")
    pg.set_defaults(func=cmd_purge)

    dd = sub.add_parser("dedupe", help="delete the lower copy of a film held in two or more folders")
    dd.add_argument("--source", required=True, help="scan root (to tell loose files from per-film folders)")
    dd.add_argument("--apply", action="store_true", help="actually delete (default is a dry run)")
    dd.set_defaults(func=cmd_dedupe)

    t = sub.add_parser("tidy", help="strip release junk from film folders (keeps the film and its subtitles)")
    t.add_argument("--source", help="scan root (to tell loose files from per-film folders)")
    t.add_argument("--apply", action="store_true", help="actually remove junk (default is a dry run)")
    t.set_defaults(func=cmd_tidy)

    args = p.parse_args()
    PURGE_LIST = Path(args.purge_list).expanduser()
    args.func(args)


if __name__ == "__main__":
    main()
