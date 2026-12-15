# ai_nas

NAS-related work (Synology DS920+).

- [setup.md](setup.md) — DS412+ replacement, disk migration, DSM install, media serving, VPN, and the open Volume 1 file-system issue.

## Clone

```
git clone https://github.com/paterake/ai_nas
```

Overrides: put `overrides.csv` (columns `name,title,year,imdb_id`, plus an optional `franchise`) in the workdir to correct a film that `enrich` gets wrong, or to put a film in a series Wikidata misses. `name` is the release folder or file name; an `imdb_id` is looked up on OMDb directly, otherwise the corrected title and year are searched. Episodes (`SxxEyy`, season folders) get status `tv` and are left alone by `move`, `purge` and `tidy`.
