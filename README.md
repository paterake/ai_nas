# ai_nas

NAS-related work (Synology DS920+) and a Raspberry Pi Kodi player for its films. Modules are in [implementation/](implementation/README.md):

- NAS setup (the DS920+ box): [implementation/nas_setup/docs/RUNBOOK.md](implementation/nas_setup/docs/RUNBOOK.md)
- NAS media handling (scan, rate, purge films): [implementation/nas_media/docs/RUNBOOK.md](implementation/nas_media/docs/RUNBOOK.md)
- Pi Kodi player (spare Raspberry Pi 2 playing the NAS films): [implementation/pi_kodi/docs/RUNBOOK.md](implementation/pi_kodi/docs/RUNBOOK.md)

Family film taste, for choosing films to add: [film_taste.md](implementation/nas_media/docs/film_taste.md).

Open: back up the `video` share, or turn on its recycle bin, before any `purge --apply` (`implementation/nas_setup/docs/RUNBOOK.md` also lists the Volume 1 file-system warning, whose fix starts with a backup).

```
git clone https://github.com/paterake/ai_nas
```

## Operator interventions by run

- 2026-12-16 nas-dir1 interventions=3
- 2026-12-16 nas-ren-dir0 interventions=5
- 2026-12-16 nas-fix-dir0 interventions=1
- 2026-12-16 nas-slim-dir0 interventions=0
