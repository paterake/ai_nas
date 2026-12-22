# Synology DS920+ Setup

Record of replacing the failed DS412+ with a DS920+, migrating the original disks, and bringing the unit into service.

## Hardware

- Unit: Synology DS920+, Intel Celeron J4125 (Gemini Lake), running DSM 7.
- RAM: 4 GB soldered, plus one free SO-DIMM slot.
- Disks: four drives carrying the volume migrated from the DS412+.
- Address: `192.168.68.59` on the home LAN (DSM on port 5000, Plex on port 32400); `ds920plus` / `100.122.54.92` on the tailnet.

## Why the DS412+ was replaced

The DS412+ failed to boot the DSM system partition. It looped on `error 13` (`err_patch`) during both Migration and Reinstallation, with a verified-good DSM 6.2.4 `.pat` file — pointing at failure of the internal flash (DOM) or RAM rather than a corrupt download. Before replacing the unit, all four drives were read through a SATA-to-USB dock on macOS and confirmed healthy: a consistent 4-disk RAID5 / SHR-1 ext4 array, all disks at the same event count (15931), none flagged faulty. The DSM 6.2.4 installer reported the volume as `Migratable`, so the data was intact and only the chassis was replaced.

Replacement had to be an x86 "Plus" model so the disks could migrate directly. The DS415+ was ruled out (Intel Atom C2000 clock bug). Shortlist: DS918+, DS920+, DS1520+, DS423+, DS923+.

## Migration

1. The DS920+ detected the four DS412+ disks as **Migratable**.
2. Chose **Retain system configurations** to keep shares and user settings.
3. Installed DSM 7.4.1 via the **automatic internet download** option — a locally downloaded `.pat` was corrupt (missing the tar `ustar` header, so it was not a valid archive).
4. Created a custom administrator account instead of the default `admin`.
5. Left the **Web Assistant** (find.synology.com) checkbox unchecked to limit device broadcasting.
6. Used the web installer at `192.168.68.59:5000`. Synology Assistant was installed via Homebrew and then removed to avoid pulling in Rosetta 2 on Apple Silicon.

The migrated volume is **Volume 1**, mounted at `/dev/mapper/cachedev_0`: 8.2 TB total, 2.7 TB used (~33%, 5.5 TB free). It stays **ext4**, so Btrfs features (data checksumming, self-healing) are not available without a full rebuild.

On first boot, DSM automatically started a full RAID consistency check (data scrub). The unit was left powered on until it finished. Streaming 1080p during the scrub is safe; high-bitrate 4K may stutter while disk I/O is shared.

## Media serving

Video Station and the DS video app were retired in recent DSM 7 releases (7.2.2 and later), so they are not an option here. Two routes were set up:

- **Synology Media Server (DLNA)** — installed from Package Center; the Samsung TV browses the NAS natively as a connected device with no TV-side app. Folders must be selected explicitly in Browsing Settings before they appear. No posters/metadata.
- **Plex Media Server** — installed for a richer UI and transcoding. Claimed to the Plex account and reachable at `192.168.68.59:32400`.
  - Plex library settings (libraries, folders, scan options) could not be read without logging in: recording them is an operator step.

Notes that bit during setup:

- Plex remote access and the account site (`account.plex.tv`) are blocked while NordVPN is on (Cloudflare 403). Disable the VPN on the Mac for the account pages and use the **local LAN IP** for management.
- QuickConnect does **not** forward Plex port 32400, and its URLs can return `400 Bad Request` on that port — use the LAN IP.
- DSM 7 requires granting the `PlexMediaServer` system user **Read** on shared folders, or the library scan finds nothing.
- Plex updates must be installed manually via `.spk`; the in-app updater can't self-modify a Synology package.

## Remote access (Tailscale)

The NAS runs the Tailscale package and is on the tailnet as `ds920plus` (`100.122.54.92`), with MagicDNS on. The Mac is `mbp16-m1max` (`100.93.214.62`). Machines are managed at `https://console.tailscale.com/admin/machines`.

Away from the home network, use the tailnet name in place of the LAN IP:

- DSM: `ds920plus:5000` / `ds920plus:5001`.
- Plex: `ds920plus:32400/web`.
- SMB: `//<user>@ds920plus/video` (or the `100.122.54.92` address).
- DLNA (port 50001) does not answer over Tailscale; it is LAN-only.

No subnet router: only the NAS itself is reachable, not the rest of `192.168.68.0/24`. The operator chose this ("ds920plus is fine").

Notes that bit during setup:

- **NordVPN on the Mac blocks Tailscale traffic.** `tailscale ping ds920plus` succeeds but normal ping and TCP connections time out. Disconnecting NordVPN on the Mac opened every port (proven 2026-12-21). Check this before suspecting the NAS firewall.
- The Tailscale package on the NAS is old (1.58.2). Update it from Package Center while on the LAN.

## VPN (NordVPN via built-in OpenVPN client)

Configured the DSM built-in OpenVPN client to route the whole NAS through NordVPN.

- Server: `uk2431.nordvpn.com`, using the **Legacy** UDP configuration file. Legacy `.ovpn` avoids "unrecognized option" errors from OpenVPN 2.6+ directives that DSM's older client rejects. DSM has no native WireGuard/NordLynx support.
- Credentials: NordVPN **service credentials**, not the account login.
- Advanced settings: **Use default gateway on remote network** on, **Reconnect when the VPN connection is lost** on.

Verified over SSH with `curl ipinfo.io/json`: the NAS exits through a Manchester node (`187.13.194.98`, PacketHub S.A. hosting), no leak.

Caveat: while the VPN is active with the default-gateway option, inbound remote access (QuickConnect, Plex remote) is broken — NordVPN has no port forwarding. Local LAN access is unaffected. The client also needs a manual reconnect after a reboot.

The DSM built-in client has no native kill switch and cannot run at the same time as the VPN Server package.

## Open issue: Volume 1 file system warning

Volume 1 reports a persistent "File system error detected" / Warning even though all four drives pass SMART and the RAID pool is healthy. SSH diagnostics (`dmesg`, logs) traced it to **ext4 metadata corruption from around 2020**, on the old DS412+ unit — corrupted inodes and extended attributes (inodes 4770109, 6565693, 4821680, 4821674). The volume is mounted read-write and 33% full, so neither space nor a read-only mount is the cause. The indexing service (`synoindexscand`) re-triggers the errors during scans, which is why the GUI file-system check never clears the flag.

Recovery plan, in order:

1. Back up the data to an external drive.
2. Stop Plex and the Indexing Service.
3. Run an offline `e2fsck` (unmount via `syno_poweroff_task`, then check the volume).
4. Delete and rebuild the volume only as a last resort.

## Tune-up notes

- One free RAM slot is available (4 GB soldered); DS920+ accepts a larger unofficial module.
- Universal Search indexing and thumbnail conversion are the main CPU/disk churn sources; tune or disable when not needed.
- NVMe caching gives little benefit for sequential media streaming.
- Disable HDD hibernation on a RAID array to reduce spin-up stress.
- Disable SSH when not actively troubleshooting.
- Plex hardware transcoding uses Intel Quick Sync but needs a paid Plex Pass; without it, high-bitrate/4K files transcoded on CPU may stutter.
