# Raspberry Pi 2 as a Kodi player for the NAS

Turns the spare Raspberry Pi 2 Model B kit (ModMyPi, 2015) into a Kodi box on an HDMI TV. It plays films from the DS920+ `video` share. The NAS stays the only server; the Pi is a player.

## What the Pi 2 can and cannot do

- 32-bit ARM (Cortex-A7), 1 GB RAM, 100 Mbit Ethernet, USB 2.0.
- Hardware video decode for **H.264 up to 1080p** only. HEVC (H.265), 10-bit and 4K files stutter or fail. For those, use Plex on the TV (the DS920+ transcodes).
- The Pi now runs on the cabin Wi-Fi (see "Cabin deployment" below). At home, prefer the wired Ethernet cable: the 2015 Nano Wi-Fi dongle is too slow for high-bitrate files.
- It cannot be a current media server: Jellyfin 10.11 dropped 32-bit ARM, and Plex is already on the NAS.

## 1. Flash LibreELEC

LibreELEC 12 still ships a 32-bit image for Pi 2/3, named `LibreELEC-RPi2.arm-<version>.img.gz`.

1. Put the 32 GB microSD in a microSD-to-SD adapter and use the Mac's built-in SD slot. The kit's old USB reader was not detected by the Mac.
2. Install Raspberry Pi Imager (`brew install --cask raspberry-pi-imager`), choose **Raspberry Pi 2**, then **Media player OS → LibreELEC (Raspberry Pi 2/3)**. You can also download the RPi2 image from libreelec.tv/downloads and use "Use custom".
3. Write it. **This erases the card**, including the old Raspberry Pi OS on it.

## 2. First boot

1. Fit the heat sinks and case, then connect HDMI to the TV, the Ethernet cable to the router, and the wireless keyboard dongle. Power on with the 5V 2A supply last.
2. The LibreELEC wizard: set the hostname to `pi-kodi`, leave networking on wired, and turn **SSH on**. Set a new root password when asked; don't keep the default.
3. Settings → System → Display: set the TV's resolution and refresh rate. For 50/60 fps H.264, add `force_turbo=1` to `config.txt` if audio drifts (edit it over SSH: `mount -o remount,rw /flash`, edit `/flash/config.txt`, then reboot).

## 3. Add the NAS films

Pick one route.

### A. SMB share (posters, recommended)

1. On the NAS: use the existing `video` user, which has **Read only** on the `video` share and no other access. No new user is needed.
2. On the NAS (File Services → SMB → Advanced): the minimum SMB protocol can stay at SMB2. Kodi 21 speaks SMB2/3.
3. In Kodi: Videos → Files → Add videos → Browse → Add network location → protocol **SMB**, server `192.168.68.61`, share `video`, user `video`, then enter the password. Kodi stores the password on the Pi, not in this repo.
4. Set content: **Movies**, scraper **The Movie Database Python**. Folder layout: tick "Movies are in separate folders that match the movie title", because the share has one folder per film (see `implementation/nas_media/nas_media_cleanup.py`).

Or copy [sources.xml](../../../config/pi_kodi/sources.xml) to `/storage/.kodi/userdata/sources.xml` over SSH (`scp config/pi_kodi/sources.xml root@pi-kodi:/storage/.kodi/userdata/sources.xml`), restart Kodi, then set the content type as in step 4. Kodi asks for the password the first time.

### B. DLNA (no setup on the NAS)

Synology Media Server already runs on the NAS. In Kodi: Videos → Files → Add videos → Browse → **UPnP devices** → the DS920+. No posters or library, the same as the Samsung TV's view.

### C. Plex (one library with the NAS)

Install a Plex client add-on (PM4K is the usual one; check how it is currently installed before relying on this step), sign in, and pick the DS920+ server. Watched status stays in step with Plex on the TV. Plex can transcode HEVC/4K files to H.264 for the Pi.

## 4. Subtitles

Kodi plays subtitles built into the file (common in `.mkv`) and `.srt` files next to the film with the same name as the video (`Heat (1995).mkv` and `Heat (1995).en.srt`).

To find and download subtitles:

1. Settings → Add-ons → Install from repository → Subtitles → **OpenSubtitles.com**.
2. Create a free account at opensubtitles.com and enter it in the add-on's settings. The free account has a daily download limit.
3. Settings → Player → Language:
   - **Preferred subtitle language:** English.
   - **Default movie service:** OpenSubtitles.com.
   - **Subtitle storage location:** **Custom location**, a folder on the Pi such as `/storage/subtitles`. The default saves next to the film, which fails because the `video` user can only read the NAS.
4. While a film plays: subtitle button → **Download**, then pick one.

## Limits and checks

- If a film stutters, check its codec (Kodi: `o` key during playback). HEVC/4K means it needs route C or another player.
- The Pi now reaches the NAS off the home LAN through Tailscale (see "Cabin deployment" below).

## Cabin deployment (2026-12-24)

The Pi was moved to the cabin Wi-Fi (operator: "did not work well on the home network"). It reaches the NAS over Tailscale.

Facts (done and observed):

- LibreELEC 12 has no Tailscale add-on (LE13 only, per the LibreELEC forum). Tailscale 1.106.6 (arm static binary) is installed in `/storage/tailscale`.
- Systemd unit `/storage/.config/system.d/tailscaled.service`: `ExecStart=/storage/tailscale/tailscaled --statedir=/storage/.config/tailscale`, `After=` and `Wants=network-online.target`, `Restart=on-failure`, `WantedBy=multi-user.target`.
- Tailnet node `pi-kodi`, `100.80.204.80`; key expiry disabled.
- SSH: `root@pi-kodi` (cabin LAN `192.168.1.114`). The password is in the age secret `KODI_SSH` (name only; use `$KODI_SSH`).
- Kodi source changed to `smb://100.122.54.92/video/`; the previous file is `/storage/.kodi/userdata/sources.xml.bak-home-lan`. The library may need a re-scan. `config/pi_kodi/sources.xml` in this repo matches.
- `tailscale status` health shows a connmark kernel-module warning; it did not stop the node joining.

Gotchas:

- `pkill -f 'tailscale up'` over ssh matches the ssh shell's own command line and kills the session. Use `pkill -f '[t]ailscale up'`.
- The first approval was lost when `tailscaled` lost the control server at 14:42. Fix: `systemctl restart tailscaled`, then `tailscale up --hostname=pi-kodi --force-reauth`, and approve the new link.

The NAS outage that stopped cabin playback (off the tailnet from 2026-12-23) was resolved on 2026-12-26: see [Resolved incident: NAS off Tailscale](../../nas_setup/docs/RUNBOOK.md#resolved-incident-nas-off-tailscale-2026-12-23-to-2026-12-26).

Not yet verified: cabin playback after the fix. `pi-kodi` was offline in Tailscale on 2026-12-26 (last seen a day earlier, likely powered off at the cabin).
