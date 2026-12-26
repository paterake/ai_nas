# Synology DS920+ Setup

Record of replacing the failed DS412+ with a DS920+, migrating the original disks, and bringing the unit into service.

## Hardware

- Unit: Synology DS920+, Intel Celeron J4125 (Gemini Lake), running DSM 7.
- RAM: 4 GB soldered, plus one free SO-DIMM slot.
- Disks: four drives carrying the volume migrated from the DS412+.
- Address: `192.168.68.61` on the home LAN, reserved in the Deco app (More > Advanced > Address Reservation); DSM on port 5000, Plex on port 32400; `ds920plus` / `100.122.54.92` on the tailnet.

## Browser addresses

On the home (Deco) network:

- DSM: `http://192.168.68.61:5000`. It redirects to `https://192.168.68.61:5001`. If DSM still has its default self-signed certificate, the browser warns that the connection is not private (Advanced > Proceed).
- Plex: `http://192.168.68.61:32400/web`.

From a device on the tailnet, at home or away: `http://ds920plus:5000` and `http://ds920plus:32400/web` (see "Remote access (Tailscale)"). On 2026-12-26 `ds920plus:5000` answered from the Mac at home, resolved to `100.122.54.92`; `ds920plus.local` did not answer (curl got no connection).

On macOS, the browser needs Privacy & Security > Local Network turned on to reach LAN addresses; without it Chrome showed an error page for the NAS.

## Why the DS412+ was replaced

The DS412+ failed to boot the DSM system partition. It looped on `error 13` (`err_patch`) during both Migration and Reinstallation, with a verified-good DSM 6.2.4 `.pat` file — pointing at failure of the internal flash (DOM) or RAM rather than a corrupt download. Before replacing the unit, all four drives were read through a SATA-to-USB dock on macOS and confirmed healthy: a consistent 4-disk RAID5 / SHR-1 ext4 array, all disks at the same event count (15931), none flagged faulty. The DSM 6.2.4 installer reported the volume as `Migratable`, so the data was intact and only the chassis was replaced.

Replacement had to be an x86 "Plus" model so the disks could migrate directly. The DS415+ was ruled out (Intel Atom C2000 clock bug). Shortlist: DS918+, DS920+, DS1520+, DS423+, DS923+.

## Migration

1. The DS920+ detected the four DS412+ disks as **Migratable**.
2. Chose **Retain system configurations** to keep shares and user settings.
3. Installed DSM 7.4.1 via the **automatic internet download** option — a locally downloaded `.pat` was corrupt (missing the tar `ustar` header, so it was not a valid archive).
4. Created a custom administrator account instead of the default `admin`.
5. Left the **Web Assistant** (find.synology.com) checkbox unchecked to limit device broadcasting.
6. Used the web installer at `192.168.68.61:5000`. Synology Assistant was installed via Homebrew and then removed to avoid pulling in Rosetta 2 on Apple Silicon.

The migrated volume is **Volume 1**, mounted at `/dev/mapper/cachedev_0`: 8.2 TB total, 2.7 TB used (~33%, 5.5 TB free). It stays **ext4**, so Btrfs features (data checksumming, self-healing) are not available without a full rebuild.

On first boot, DSM automatically started a full RAID consistency check (data scrub). The unit was left powered on until it finished. Streaming 1080p during the scrub is safe; high-bitrate 4K may stutter while disk I/O is shared.

## Media serving

Video Station and the DS video app were retired in recent DSM 7 releases (7.2.2 and later), so they are not an option here. Two routes were set up:

- **Synology Media Server (DLNA)** — installed from Package Center; the Samsung TV browses the NAS natively as a connected device with no TV-side app. Folders must be selected explicitly in Browsing Settings before they appear. No posters/metadata.
- **Plex Media Server** — installed for a richer UI and transcoding. Claimed to the Plex account and reachable at `192.168.68.61:32400`.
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
- The Tailscale package on the NAS stays on 1.58.2 (operator: "leave it on 1.58.2"). Synology's Package Center catalogue tops out at that version.
- Newer versions come only as Tailscale's own DSM 7 package from `pkgs.tailscale.com` (`tailscale-x86_64-<ver>-dsm7.spk`, checksum in the matching `.sha256`), installed through Package Center > Manual Install. The 1.106.6 `.spk` was downloaded and verified but not installed.

## VPN (NordVPN via built-in OpenVPN client)

Configured the DSM built-in OpenVPN client to route the whole NAS through NordVPN.

- Server: `uk2431.nordvpn.com`, using the **Legacy** UDP configuration file. Legacy `.ovpn` avoids "unrecognized option" errors from OpenVPN 2.6+ directives that DSM's older client rejects. DSM has no native WireGuard/NordLynx support.
- Credentials: NordVPN **service credentials**, not the account login.
- Advanced settings: **Use default gateway on remote network** on, **Reconnect when the VPN connection is lost** on.

Verified over SSH with `curl ipinfo.io/json`: the NAS exits through a Manchester node (`187.13.194.98`, PacketHub S.A. hosting), no leak.

Caveat: while the VPN is active with the default-gateway option, inbound connections from the internet (direct QuickConnect, Plex remote access) do not work, because NordVPN has no port forwarding. The NAS still registers with QuickConnect through the tunnel: on 2026-12-26, with the VPN on and working, `get_server_info` for `paterake` returned errno 0 with server details. Local LAN access is unaffected. The client also needs a manual reconnect after a reboot.

The DSM built-in client has no native kill switch and cannot run at the same time as the VPN Server package.

## Resolved incident: NAS off Tailscale (2026-12-23 to 2026-12-26)

Resolved 2026-12-26 on the home network.

- **Symptom:** `ds920plus` went off the tailnet on 2026-12-23 at 18:48 GMT, after a Deco firmware update rebooted the mesh. QuickConnect `paterake` returned errno 4, suberrno 0, with empty sites.
- **Cause (confirmed):** DSM showed the NordVPN profile "Connected" (tunnel `10.100.0.2`, default gateway `10.100.0.1`, DNS `103.86.96.100`), but it had passed no traffic since that reboot. The NAS did not reboot (uptime 6 days) and the Tailscale package was running throughout.
- **Evidence:** the DSM API call `SYNO.Core.Package.Server` `list` (`blforce=true`) timed out after 33 s with error 117 before the fix, and answered in about 1 s with 105 packages after.
- **Fix:** Control Panel > Network > Network Interface > VPN - nordvpn > **Disconnect**, then **Connect**. Tailscale reconnected by itself (direct `192.168.68.61:41641`; SMB port 445 open from the Mac over the tailnet).

If it happens again:

1. Symptom: `ds920plus` is offline in the Tailscale console, and QuickConnect `get_server_info` for `paterake` returns errno 4, suberrno 0, empty sites (a healthy NAS returns errno 0; checked with the VPN on).
2. On the home LAN, look at DSM (`http://192.168.68.61:5000`) or run the package-server check above. A "Connected" VPN status does not prove the tunnel works.
3. Disconnect, then Connect the VPN profile.
4. If Plex Web then shows "Not authorised" / "You do not have access to this server." on the library, restart Plex Media Server (this session used `SYNO.Core.Package.Control` stop then start with id `PlexMediaServer`). On 2026-12-26 the server stayed in that state after the internet came back, and reloading did not clear it; after the restart the Films library opened.

Operator decisions:

- Keep the NordVPN profile as is, with the default gateway on ("keep the vpn as is"). This accepts that a dead tunnel cuts the NAS off.
- Leave Tailscale on 1.58.2 (see "Remote access (Tailscale)").

Access notes for agents:

- The age secrets `DS_VIDEO_ADMIN_USER` / `DS_VIDEO_ADMIN_PASS` (names only) are a non-admin DSM account: DSM API login works, but VPN settings return error 105 and SSH is refused.
- Admin work needs the operator signed in to DSM in Chrome (Chrome needs macOS Privacy & Security > Local Network on). In that page, `fetch` calls to `/webapi/entry.cgi` with `SYNO.SDS.Session.SynoToken` run as the admin.

Open oddity: the DSM General tab shows alternative DNS `192.168.1.1`, which is not on the home `192.168.68.x` network. It is harmless while the VPN DNS works, and was not changed.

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
