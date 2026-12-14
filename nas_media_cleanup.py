#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["requests>=2.31"]
# ///
"""NAS media cleanup: rate films with OMDb and sort them into genre folders.

Pipeline. Each step is a subcommand and reads the previous step's output:

  scan     list video files under the source folder, parse title/year  -> films.csv
  enrich   look up IMDb rating, RT % and genre via OMDb               -> films_enriched.csv
  report   list low-rated films for review                           -> low_rated.csv
           (films in a trilogy/box set are held back separately)
  tidy     strip release junk (.nfo/.txt/samples/promo videos) from each
           film folder, keeping the film and its subtitles           -> tidy.csv
  move     move films into <dest>/<Genre>/ (dry-run unless --apply)  -> moves.csv
  purge    delete the low-rated film folders (dry-run unless --apply) -> purged.csv

Examples:
  uv run nas_media_cleanup.py scan  --source /Volumes/video
  uv run nas_media_cleanup.py enrich                          # uses $OMDB_API_KEY
  uv run nas_media_cleanup.py report
  uv run nas_media_cleanup.py tidy --source /Volumes/video                 # dry run
  uv run nas_media_cleanup.py tidy --source /Volumes/video --apply
  uv run nas_media_cleanup.py move --dest /Volumes/video/Genres            # dry run
  uv run nas_media_cleanup.py move --dest /Volumes/video/Genres --apply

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
import time
from pathlib import Path
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".wmv", ".flv", ".ts", ".mpg", ".mpeg", ".webm", ".divx"}
OMDB_URL = "https://www.omdbapi.com/"

# OMDb returns HTTP 200 with a JSON error body; only some of these mean the film
# really is absent. Quota/limit errors (and a bad key) must not be cached as
# "not found" - they should be retried on a later run instead.
QUOTA_ERRORS = re.compile(r"request limit|limit reached|too many requests|rate limit|invalid api key", re.I)


class OmdbQuotaError(Exception):
    """OMDb refused the request because the daily/key quota is spent."""


# Runtime outputs (the CSV working files and the OMDb ratings cache) live in the
# dataplane, not in the repo. The cache means each film is rated once and reused.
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
# Non-video side-files a release ships with; never the film, so tidy removes them.
JUNK_EXTS = {".nfo", ".txt", ".sfv", ".md5", ".url", ".lnk", ".db", ".torrent", ".ini", ".exe"}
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
    if not root.is_dir():
        sys.exit(f"error: source folder not found: {root}")
    return root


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
    if os.path.ismount(mountpoint):
        return mountpoint
    mountpoint.mkdir(parents=True, exist_ok=True)
    print(f"mounting //{host}/{share} -> {mountpoint}", file=sys.stderr)
    url = f"//{quote(user, safe='')}:{quote(pw, safe='')}@{host}/{quote(share, safe='')}"
    proc = subprocess.run(["mount_smbfs", url, str(mountpoint)], capture_output=True, text=True)
    if proc.returncode != 0:
        # mount_smbfs echoes the URL (with credentials) on failure - redact it first.
        detail = proc.stderr.strip().replace(quote(pw, safe=""), "****").replace(pw, "****")
        sys.exit(f"error: mount_smbfs failed (exit {proc.returncode}) for //{user}@{host}/{share}\n  {detail}")
    return mountpoint


# --------------------------------------------------------------------------- scan

def workdir_of(args) -> Path:
    """The dataplane working dir (created if missing) that holds the CSV/cache files."""
    d = Path(args.workdir).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


def cmd_scan(args) -> None:
    root = resolve_root(args)
    dest = Path(args.dest).expanduser().resolve() if args.dest else None
    rows, skipped = [], 0
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXTS:
            continue
        if dest and dest in p.parents:
            continue
        if any(part.startswith(".") for part in p.relative_to(root).parts):
            continue
        if SKIP_NAMES.match(p.stem.strip()):
            skipped += 1
            continue
        title, year = parse_name(p.stem)
        # The folder often carries the title/year the file name omits (e.g. a
        # file named only "720p-...-ac3.mkv" inside "Race 2 - ... - AC3 [DDR]").
        if not title or not year:
            ft, fy = parse_name(p.parent.name)
            if not title and ft:
                title, year = ft, year or fy
            elif ft and fy and len(ft) >= len(title):
                title, year = ft, fy
        if not title:
            skipped += 1
            continue
        rows.append({"path": str(p), "filename": p.name, "title": title, "year": year or ""})
    out = workdir_of(args) / "films.csv"
    with out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["path", "filename", "title", "year"])
        w.writeheader()
        w.writerows(rows)
    print(f"scanned {len(rows)} video files under {root} ({skipped} side-files skipped)\nwrote {out}")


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


def omdb_lookup(session, apikey, title, year, cache) -> dict:
    key = f"{title.lower()}|{year or ''}"
    if key in cache:
        return cache[key]
    params = {"apikey": apikey, "t": title, "plot": "short"}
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
    if data.get("Response") == "False":  # last resort: title search, then take the first hit
        found = session.get(OMDB_URL, params={"apikey": apikey, "s": title}, timeout=20).json()
        if is_quota_error(found):
            raise OmdbQuotaError(found.get("Error", "quota error"))
        hit = (found.get("Search") or [None])[0]
        if hit:
            data = session.get(OMDB_URL, params={"apikey": apikey, "i": hit["imdbID"],
                                                 "plot": "short"}, timeout=20).json()
            if is_quota_error(data):
                raise OmdbQuotaError(data.get("Error", "quota error"))
    cache[key] = data
    return data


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


def cmd_enrich(args) -> None:
    workdir = workdir_of(args)
    films = list(csv.DictReader((workdir / "films.csv").open()))
    apikey = args.apikey or os.environ.get("OMDB_API_KEY")
    if not apikey:
        sys.exit("error: set $OMDB_API_KEY (secret-set OMDB_API_KEY) or pass --apikey")
    cache_path = workdir / "omdb_cache.json"
    cache = load_cache(cache_path)
    session = build_session()
    out_rows, lookups = [], 0
    quota_stopped = False
    for i, row in enumerate(films, 1):
        key = f"{row['title'].lower()}|{row['year']}"
        fresh = key not in cache
        if quota_stopped or (fresh and lookups >= args.max_lookups):
            row.update({"status": "deferred", "matched_title": "", "matched_year": "",
                        "imdb_id": "", "type": "", "imdb_rating": "", "imdb_votes": "",
                        "rt_rating": "", "main_genre": "", "genres": ""})
            out_rows.append(row)
            continue
        try:
            data = omdb_lookup(session, apikey, row["title"], row["year"], cache)
        except OmdbQuotaError as exc:
            print(f"  quota reached ({exc}); deferring the remaining lookups", file=sys.stderr)
            quota_stopped = True
            row.update({"status": "deferred", "matched_title": "", "matched_year": "",
                        "imdb_id": "", "type": "", "imdb_rating": "", "imdb_votes": "",
                        "rt_rating": "", "main_genre": "", "genres": ""})
            out_rows.append(row)
            continue
        except requests.RequestException as exc:
            row.update({"status": f"error: {exc}", "matched_title": "", "matched_year": "",
                        "imdb_id": "", "type": "", "imdb_rating": "", "imdb_votes": "",
                        "rt_rating": "", "main_genre": "", "genres": ""})
            out_rows.append(row)
            continue
        if fresh:
            lookups += 1
            save_cache(cache_path, cache)
            time.sleep(args.sleep)
        if data.get("Response") == "False":
            row.update({"status": "not_found", "matched_title": "", "matched_year": "",
                        "imdb_id": "", "type": "", "imdb_rating": "", "imdb_votes": "",
                        "rt_rating": "", "main_genre": "", "genres": ""})
        else:
            imdb, rt, genres = extract(data)
            row.update({"status": "matched", "matched_title": data.get("Title", ""),
                        "matched_year": data.get("Year", ""), "imdb_id": data.get("imdbID", ""),
                        "type": data.get("Type", ""), "imdb_rating": imdb or "",
                        "imdb_votes": data.get("imdbVotes", ""), "rt_rating": rt if rt is not None else "",
                        "main_genre": genres[0] if genres else "", "genres": ", ".join(genres)})
        out_rows.append(row)
        if i % 25 == 0:
            print(f"  {i}/{len(films)} ({lookups} new lookups this run)", file=sys.stderr)
    fields = ["path", "filename", "title", "year", "status", "matched_title", "matched_year",
              "imdb_id", "type", "imdb_rating", "imdb_votes", "rt_rating", "main_genre", "genres"]
    out = workdir / "films_enriched.csv"
    with out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(out_rows)
    matched = sum(1 for r in out_rows if r["status"] == "matched")
    print(f"{matched}/{len(out_rows)} matched, {lookups} new lookups this run\nwrote {out}")


# ------------------------------------------------------------------------- report

def is_low(imdb: str, rt: str) -> bool:
    try:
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
    folder is named like a collection, or its title stem is shared by two or
    more films (numbered sequels such as "Toy Story 2").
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
    unmatched = [r for r in rows if r["status"] == "not_found"]
    print(f"{len(drop)} low-rated films to review (IMDb <= 5 or RT < 60%) -> {workdir / 'low_rated.csv'}")
    print(f"{len(held)} low-rated films held back as part of a collection "
          f"-> {workdir / 'low_rated_collections.csv'}")
    print(f"{len(unmatched)} films not found on OMDb")
    if unmatched and args.list_unmatched:
        for r in unmatched:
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


# --------------------------------------------------------------------------- move

def safe_name(name: str) -> str:
    return re.sub(r"[^\w\- ]+", "", name).strip() or "_Unknown"


def cmd_move(args) -> None:
    workdir = workdir_of(args)
    rows = list(csv.DictReader((workdir / "films_enriched.csv").open()))
    if not rows:
        sys.exit("error: films_enriched.csv is empty - run scan/enrich first")
    root = (Path(args.source).expanduser() if args.source
            else Path(os.path.commonpath([r["path"] for r in rows])))
    dest_root = Path(args.dest).expanduser()
    moves, used = [], set()
    for r in rows:
        genre = safe_name(r["main_genre"]) if r["status"] == "matched" and r["main_genre"] else "_Unknown"
        video = Path(r["path"])
        # A file loose in a top-level folder moves on its own; one inside a
        # per-film release folder takes the whole folder with it.
        unit = video if video.parent.parent == root else video.parent
        n = 2
        target = dest_root / genre / unit.name
        while str(target) in used or target.exists():
            stem, suffix = (unit.stem, unit.suffix) if unit.is_file() else (unit.name, "")
            target = dest_root / genre / f"{stem} ({n}){suffix}"
            n += 1
        used.add(str(target))
        moves.append({"src": str(unit), "dest": str(target), "genre": genre,
                      "kind": "folder" if unit.is_dir() else "file"})
    out = workdir / "moves.csv"
    with out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["src", "dest", "genre", "kind"])
        w.writeheader()
        w.writerows(moves)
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
    print(f"moved {done} items into {dest_root}")


# --------------------------------------------------------------------------- purge

def cmd_purge(args) -> None:
    workdir = workdir_of(args)
    rows = list(csv.DictReader((workdir / "low_rated.csv").open()))
    if not rows:
        sys.exit("error: low_rated.csv is empty - run report first")
    if not args.source:
        sys.exit("error: pass --source (the scan root) so the whole film folder is removed")
    root = Path(args.source).expanduser()
    # One low-rated film maps to one unit (its release folder, or a loose file).
    units = {}
    for r in rows:
        video = Path(r["path"])
        unit = video if video.parent.parent == root else video.parent
        units.setdefault(str(unit), r)
    units = dict(sorted(units.items()))
    unsafe = [u for u in units if root not in Path(u).parents]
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
    audit = []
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
        audit.append({"path": u, "title": r.get("matched_title", ""), "year": r.get("matched_year", ""),
                      "imdb_rating": r.get("imdb_rating", ""), "rt_rating": r.get("rt_rating", ""),
                      "genre": r.get("main_genre", "")})
        print(f"  deleted {u}")
    write_csv(workdir / "purged.csv", audit,
              ["path", "title", "year", "imdb_rating", "rt_rating", "genre"])
    print(f"deleted {done} items; wrote {workdir / 'purged.csv'}")


# --------------------------------------------------------------------------- tidy

def junk_in(folder: Path) -> list[Path]:
    """Immediate children of a release folder that are junk (not the film or its subs).

    Kept: the film video itself, subtitle files, and subtitle folders. Removed:
    side-files (.nfo/.txt/...), sample/promo videos (SKIP_NAMES), and folders
    named like a sample. Anything else is left alone.
    """
    junk = []
    for p in folder.iterdir():
        if p.is_dir():
            if SUBTITLE_DIRS.match(p.name):
                continue                          # keep subtitles
            if SKIP_NAMES.match(p.name.strip()):
                junk.append(p)                    # e.g. a "Sample" folder
            continue
        if p.suffix.lower() in SUBTITLE_EXTS:
            continue                              # keep subtitles
        if p.suffix.lower() in JUNK_EXTS or SKIP_NAMES.match(p.stem.strip()):
            junk.append(p)                        # side-file or sample/promo video
    return junk


def cmd_tidy(args) -> None:
    workdir = workdir_of(args)
    rows = list(csv.DictReader((workdir / "films_enriched.csv").open()))
    if not rows:
        sys.exit("error: films_enriched.csv is empty - run scan first")
    root = (Path(args.source).expanduser() if args.source
            else Path(os.path.commonpath([r["path"] for r in rows])))
    # One film maps to one release folder; a file loose in the root has none.
    folders = set()
    for r in rows:
        video = Path(r["path"])
        if video.parent.parent != root:
            folders.add(video.parent)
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

    e = sub.add_parser("enrich", help="OMDb lookups -> films_enriched.csv")
    e.add_argument("--apikey", help="OMDb key (default: $OMDB_API_KEY)")
    e.add_argument("--max-lookups", type=int, default=1000, help="new lookups per run (default 1000)")
    e.add_argument("--sleep", type=float, default=0.2, help="seconds between lookups")
    e.set_defaults(func=cmd_enrich)

    r = sub.add_parser("report", help="low-rated list -> low_rated.csv (+ low_rated_collections.csv)")
    r.add_argument("--list-unmatched", action="store_true", help="also print films not found on OMDb")
    r.set_defaults(func=cmd_report)

    m = sub.add_parser("move", help="move films into genre folders")
    m.add_argument("--dest", required=True, help="destination root, e.g. /Volumes/video/Genres")
    m.add_argument("--source", help="scan root (to tell loose files from per-film folders)")
    m.add_argument("--apply", action="store_true", help="actually move (default is a dry run)")
    m.set_defaults(func=cmd_move)

    g = sub.add_parser("summary", help="count films per genre")
    g.set_defaults(func=cmd_summary)

    pg = sub.add_parser("purge", help="permanently delete low-rated films (from low_rated.csv)")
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
