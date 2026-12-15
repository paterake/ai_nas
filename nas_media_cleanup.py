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
  report    list low-rated films for review                           -> low_rated.csv
            (films in a trilogy/box set are held back separately)
  tidy      strip release junk (.nfo/.txt/samples/promo videos) from each
            film folder, keeping the film and its subtitles           -> tidy.csv
  move      move films into <dest>/<Genre>/<folder> (a franchise shared by
            several films nests under its genre; superhero films land in
            <dest>/Superhero/); dry-run unless --apply                -> moves.csv
  purge     delete the low-rated film folders (dry-run unless --apply) -> purged.csv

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
        "main_genre": genres[0] if genres else "",
        "genres": ", ".join(genres),
    }


def omdb_record(data: dict) -> dict:
    """Normalize a positive OMDb response into the shared record shape."""
    imdb, rt, genres = extract(data)
    return make_record("omdb", data.get("Title", ""), data.get("Year", ""),
                       data.get("imdbID", ""), data.get("Type", ""), imdb,
                       data.get("imdbVotes", ""), rt, genres)


def tmdb_lookup(session, key, title, year, cache) -> dict | None:
    """Resolve a film via TMDB (search -> details), caching the raw JSON."""
    ckey = f"{title.lower()}|{year or ''}"
    if ckey not in cache:
        params = {"api_key": key, "query": title}
        if year:
            params["year"] = year
        found = session.get(f"{TMDB_URL}/search/movie", params=params, timeout=20).json()
        hits = found.get("results") or []
        if not hits:
            cache[ckey] = {}
        else:
            cache[ckey] = session.get(
                f"{TMDB_URL}/movie/{hits[0]['id']}",
                params={"api_key": key, "append_to_response": "external_ids"},
                timeout=20).json()
    raw = cache[ckey]
    if not raw:
        return None
    return make_record("tmdb", raw.get("title") or raw.get("original_title") or "",
                       (raw.get("release_date") or "")[:4],
                       (raw.get("external_ids") or {}).get("imdb_id") or "", "movie",
                       "", "", "", [g.get("name", "") for g in raw.get("genres") or []])


def tvdb_token(session, key) -> str:
    """Log in once per run and reuse the returned JWT for every TVDB call."""
    global TVDB_TOKEN
    if not TVDB_TOKEN:
        resp = session.post(f"{TVDB_URL}/login", json={"apikey": key}, timeout=20).json()
        TVDB_TOKEN = ((resp.get("data") or {}).get("token")) or ""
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
    """Resolve a film via TVDB (search -> extended), caching the raw JSON."""
    ckey = f"{title.lower()}|{year or ''}"
    if ckey not in cache:
        headers = {"Authorization": f"Bearer {tvdb_token(session, key)}"}
        params = {"query": title, "type": "movie"}
        if year:
            params["year"] = year
        found = session.get(f"{TVDB_URL}/search", params=params, headers=headers, timeout=20).json()
        hits = [h for h in (found.get("data") or [])
                if (h.get("type") or "").lower() == "movie"]
        if not hits:
            cache[ckey] = {}
        else:
            mid = hits[0].get("tvdb_id") or hits[0].get("id")
            detail = session.get(f"{TVDB_URL}/movies/{mid}/extended",
                                 headers=headers, timeout=20).json()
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
    for i, row in enumerate(films, 1):
        title, year = row["title"], row["year"]
        result, omdb_blocked, error = None, False, ""
        fallback = None  # first record seen (ladder order), kept when none has a genre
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
              "source"]
    out = workdir / "films_enriched.csv"
    with out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(out_rows)
    matched = sum(1 for r in out_rows if r["status"] == "matched")
    print(f"{matched}/{len(out_rows)} matched, {lookups} new OMDb lookups this run\nwrote {out}")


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
    folder is named like a collection, its title stem is shared by two or more
    films (numbered sequels such as "Toy Story 2"), or Wikidata places it in a
    collection/franchise (so a deliberately-kept set is never split by a drop).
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
    # A provider matched the film but had no genre for it, so it stays in _Unknown/.
    # Surface it here too, or a resolved-but-genre-less film is invisible everywhere.
    no_genre = [r for r in rows if r["status"] == "no_genre"]
    print(f"{len(drop)} low-rated films to review (IMDb <= 5 or RT < 60%) -> {workdir / 'low_rated.csv'}")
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
    retried. Raises requests.RequestException on a transport error (caller
    decides).
    """
    todo = [i for i in imdb_ids if i not in cache]
    for start in range(0, len(todo), WIKIDATA_BATCH):
        batch = todo[start:start + WIKIDATA_BATCH]
        query = WIKIDATA_QUERY % (" ".join('"%s"' % i for i in batch),
                                  SUPERHERO_QID, SUPERHERO_QID)
        data = session.get(WIKIDATA_URL, params={"query": query, "format": "json"},
                           timeout=60).json()
        for i in batch:                       # default: queried, nothing found
            cache.setdefault(i, {"series": {}, "prod": [], "hero": False})
        for b in data.get("results", {}).get("bindings", []):
            entry = cache.setdefault(b["imdb"]["value"],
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
    cache_path = workdir / "wikidata_franchise_cache.json"
    cache = load_cache(cache_path)
    session = build_session()
    imdb_ids = [(r.get("imdb_id") or "").strip() for r in rows]
    imdb_ids = [i for i in imdb_ids if i]
    try:
        fetch_franchises(session, imdb_ids, cache)
    except requests.RequestException as exc:
        print(f"  wikidata lookup failed: {exc}", file=sys.stderr)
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
        if row["franchise"]:
            with_franchise += 1
        if row["superhero"]:
            superheroes += 1
    write_csv(path, rows, fields)
    print(f"{len(rows)} films, {with_franchise} with a franchise, {superheroes} superhero, "
          f"{len(imdb_ids)} with an IMDb id\nwrote {path}")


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
    # A franchise only earns its own subfolder once several films share it.
    franchise_counts: dict[str, int] = {}
    for r in rows:
        fr = (r.get("franchise") or "").strip()
        if fr:
            franchise_counts[fr] = franchise_counts.get(fr, 0) + 1
    moves, used = [], set()
    for r in rows:
        genre = safe_name(r["main_genre"]) if r["status"] == "matched" and r["main_genre"] else "_Unknown"
        video = Path(r["path"])
        # A file loose in a top-level folder moves on its own; one inside a
        # per-film release folder takes the whole folder with it.
        unit = video if video.parent.parent == root else video.parent
        franchise = (r.get("franchise") or "").strip()
        if (r.get("superhero") or "").strip() == "1":
            parent = dest_root / "Superhero"          # every hero film lands together
        elif franchise and franchise_counts.get(franchise, 0) >= 2:
            parent = dest_root / genre / safe_name(franchise)
        else:
            parent = dest_root / genre
        target = parent / unit.name
        if target == unit or unit in target.parents:
            # Already in place, or the folder is (already) its own franchise
            # parent - a directory can never be moved inside itself.
            continue
        n = 2
        while str(target) in used or target.exists():
            stem, suffix = (unit.stem, unit.suffix) if unit.is_file() else (unit.name, "")
            target = parent / f"{stem} ({n}){suffix}"
            n += 1
        used.add(str(target))
        moves.append({"src": str(unit), "dest": str(target), "genre": genre,
                      "franchise": franchise, "kind": "folder" if unit.is_dir() else "file"})
    out = workdir / "moves.csv"
    with out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["src", "dest", "genre", "franchise", "kind"])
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

    r = sub.add_parser("report", help="low-rated list -> low_rated.csv (+ low_rated_collections.csv)")
    r.add_argument("--list-unmatched", action="store_true", help="also print films not found on OMDb")
    r.set_defaults(func=cmd_report)

    m = sub.add_parser("move", help="move films into genre folders")
    m.add_argument("--dest", required=True, help="destination root, e.g. /Volumes/video")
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
