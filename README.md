# Homelab dashboard

A small web page and API that shows a Proxmox VE node (host, VMs, disks, storage) and Podman containers on remote hosts.

- You can start, stop and restart VMs and containers, and read container logs.
- It opens on a Bookmarks tab with links to your other services, has a Services tab for Pi-hole, NZBGet, Sonarr/Radarr, Plex, Jellyfin, qBittorrent, Calibre and Music Assistant, a Smart home tab for Home Assistant, and the rest is on the Infrastructure tab.

**Warning: the 4-digit PIN is not strong protection.** It stops casual access on a shared screen.

- The whole dashboard needs a signed-in person: every tab, card, bookmark and family view is behind the sign-in, and the sign-in screen shows only the names and the PIN pad.
- Someone who can reach the port and guess a PIN can still get in, so run it only on a trusted network, and never expose it to the internet.
- **Stay logged in** is ticked by default: it keeps this device signed in for 30 days (saved on the server in `sessions.json`, beside `people.json`, mode 600, tokens stored as hashes), and each use gives it 30 days again.
- Untick it and the sign-in ends when the browser closes; the server also ends any sign-in after 12 hours without stay.
- The sign-in is kept per address: the same dashboard opened by another address or name (for example by IP and by host name) needs its own sign-in there. An admin's PIN reset ends that person's saved sessions.

![Dark overview with sample data](docs/screenshots/overview-dark.png)

Screenshots use sample data with placeholder names and 192.0.2.x addresses. Light theme: [overview-light.png](docs/screenshots/overview-light.png). Phone width: [dark](docs/screenshots/phone-dark.png), [light](docs/screenshots/phone-light.png). Disk panel: [disk-detail-dark.png](docs/screenshots/disk-detail-dark.png).

## What it shows
The plain address opens [Bookmarks](#bookmarks), `/#infrastructure` opens **Infrastructure** (the tab was called Metrics; the older `/#metrics` address still opens it), described here, and section links such as `/#disks` open Infrastructure at that section.

- `/#services` opens **Services**, with the Pi-hole, NZBGet, Speedtest Tracker, Sonarr, Radarr, Plex, Jellyfin, qBittorrent, Calibre, Music Assistant and Internet speed cards that are set up, ordered by card size (the Speedtest Tracker card shows the newest test from the tracker, `SPEEDTEST_TRACKER_URL` and a write-only `SPEEDTEST_TRACKER_TOKEN`; the Internet speed card shows the `internet[]` readings from `smarthome.json` until the tracker is set up); card links such as `/#nzbget` open it at that card. `/#settings` opens Settings.

- **Memory**: a VM linked in `VM_MEMORY_HOSTS` shows the memory it uses inside, `MemTotal` minus `MemAvailable`, the same way the VM reports it.
  - Other VMs show Proxmox's figure, labelled **includes cache**, because Proxmox counts file cache as used.
  - Such a figure never raises a warning or an amber bar on its own.
  - A failed or slow read keeps the last good reading marked **old** for up to an hour, then shows the Proxmox figure again.
  - Each VM's API entry says which source it used (`mem_source`: `guest` or `proxmox`).
- **Needs attention** strip: old, missing, failed or unreadable backups, certificates that end soon or have changed, memory at 90% or more (from inside the VM only, see Memory), storage at 90% or more, disks that report a failed health, and container hosts or sections that are not answering.
Every **Needs attention** or **Failing** badge (cards, section headings and this strip) has a small **i** button.

- It opens a pop-up listing each item that needs attention, with the machine, the reason in plain words and a **Go to card** link where there is one.
- Keyboard works, Escape or Close closes it, and it does not open the card's history.
- Checks: `python3 tools/browser_check.py attention-reasons attention`.
- **VM Hosts**: CPU, memory, system disk, VM and container counts.
- **LXC containers** appear in the VM list, labelled **LXC** (read only: no start, stop or restart), with memory, disk, backup age, history and an All / VMs / LXC / Stopped filter. The token needs `VM.Audit` on `/vms` (the PVEAuditor role there; with privilege separation, on both the token and its user). Proxmox sends an empty list without it, so the page then says **LXC containers not checked**.
- **Physical disks**: every disk Proxmox returns (never a hard-coded list). Click a row for details. Missing values show as "not reported". Temperature always shows **Not reported** for now.
- **Full in about N days** (system disk and each storage pool): the trend over the last 14 days of Proxmox's own history, kept for 30 minutes. A single large write is left out, and a size change or a big clean-up starts again. No number with under 7 days (**Not enough history**) or without growth (**Not growing**); **Not checked** if Proxmox refuses the history. It is an estimate, not a promise.
- **Storage space**: every storage pool the token can audit.
- **Virtual machines**: start, reboot and shut down, each with a confirm dialog.
- **Backups**: each VM shows how old its last good backup is, for example "Backed up 14 h ago".
  - It turns amber after 2 days and red after 7 (`BACKUP_WARN_DAYS`, `BACKUP_BAD_DAYS`), or red with "No backup found".
  - The dates come from Proxmox's backup tasks and their logs, so one failed VM in a job of several is noticed and shown as "Last try failed". A failed or running backup never counts.
  - If something cannot be read, the line says "Backup state unknown". List VMs you leave out on purpose in `BACKUP_SKIP_VMS`.
- **Certificates**: for Proxmox and every https bookmark, the days left, and whether the certificate is self-signed or signed by a known authority.
  - Amber under 30 days, red under 7 or expired (`CERT_WARN_DAYS`, `CERT_BAD_DAYS`). Self-signed is normal in a homelab and is not a warning.
  - A self-signed or privately signed certificate that **changed** is pointed out for 14 days, and so is a name or address that is not in the certificate.
  - Read about once a day, again after an hour if a page gave no answer, and at once for a new bookmark.
  - Bookmarks with the online check switched off are left alone.
- **Containers**: every container on each host, including stopped ones. Published ports are links. Start, restart, stop and logs, with a log viewer (pause, line count, refresh every 3 s). CPU is the use now, measured between two readings (100% is one processor core), so it shows "–" until the second refresh.
- **Container history:** clicking an app container (or pressing Enter or Space on it) opens the same over-time pop-up as a VM: CPU, Memory, Disk and Network with **Hour**, **Day**, **Week**, **Month** and **Year** choices. The solid line is the average and the dashed line the peak.
  - Disk and network are rates worked out from Podman's running totals; a restart or a gap leaves no value, shown as "no data", never a zero.
  - The server samples each container host every 5 minutes, whether or not a page is open, and keeps the readings in `container-memory.db` next to the app (not committed): raw points for 7 days, then hourly average and peak, and nothing older than a year.
  - The size is capped by `CONTAINER_HISTORY_CAP_MB` (Settings, Hosts; default 200 MB, 20 to 10240): when full, the oldest points go first.
  - `GET /api/container-history?host=…&name=…&range=hour|day|week|month|year` returns the kept points and needs sign-in.
  - Run the checks with `python3 tools/browser_check.py container-history` and the unit tests with `python3 -m pytest tests/test_container_history.py`.
- **Container image updates** (on the Services tab, with the Proxmox updates card): for each container host, whether a newer image exists in its registry.
  - The check runs about once a day, over the existing SSH connection: it reads each image's local digest and sends one HEAD request to the registry. Nothing is pulled, and nothing is changed.
  - Pinned tags (such as `16.2`) and locally built images say so and are not asked about.
  - Private registries, rate limits and offline registries show **Can't check** with the reason.
  - Turn the check off on the Settings tab (Hosts), or set `IMAGE_UPDATE_CHECK=off` in `.env`.
- **Clean-up candidates** (press **Check**; read only, and not on the normal refresh): per container host, unused images older than `CLEANUP_OLD_DAYS` (default 30), stopped containers past that age, volumes no container mounts, and the space podman reports as reclaimable.
  - For the nested libvirt VMs (`LIBVIRT_HOST`): state, how long a shut-off VM has been off, each disk's virtual size against what it really uses, snapshots (a VM with no `clean` snapshot, or an old one, is flagged), volumes no VM uses, and free pool space and RAM.
  - A host that cannot be read says **Not checked** with the reason.
  - Nothing is deleted from here, and there is no delete button.
- Filter for VMs and containers. The page refreshes every 10 seconds. Each section says how long ago its data was read and has its own **Refresh** button; after about three missed refreshes the age turns amber with the word "old". Sections can be hidden and the choice is remembered.

Each data source loads and fails on its own. If one fails, the others still show, and the last good data stays on screen marked **old**. Container hosts are queried in parallel with an 8-second limit, so one dead host cannot stall the page.

## Search

**Ctrl K** (Cmd K on a Mac), or the **Search** button in the header, searches VMs, containers, disks, storage, bookmarks and, when that tab is on, smart home devices.

- It matches names, hosts, VM numbers, images, ports, disk models and addresses, using only what the page has already loaded.
- Arrow keys and Enter choose a result: the page jumps to it, opens a hidden section and marks it for a moment; a bookmark opens its link. Searching never switches anything.

## Backups and automations

The Backups tab lists what you write in `backup_jobs.json` on the server (copy `backup_jobs.example.json`; the file is not committed). Each job has a `name`, a `kind` (`backup` or `automation`), and optionally `what`, `runs_on`, `schedule`, `destination`, `note` and `items` (grouped automations, each with `name`, `schedule` and `note`). Use host and share names: IP addresses are refused.

A job with `"source": "proxmox-vm-backups"` is read from Proxmox with the existing token (`Sys.Audit`): the result per VM, the schedule, retention, next run and last run.

Jobs without a `source` take their result from `job-status.json` next to `app.py` (not committed), written about hourly by whatever can see those jobs:

```json
{"generated": 1798000000, "jobs": {
  "Proxy config backup": {"last_run": 1797990000, "ok": true, "words": "1 file copied", "max_age_hours": 26},
  "Health checks and clean-up/Image clean-up": {"last_run": 1797400000, "ok": true, "words": "done", "max_age_hours": 170}
}}
```

Names match `backup_jobs.json`; an item in a group is `<job name>/<item name>`.

- `ok: false` is Failed, a run older than `max_age_hours` is Missed, and a group shows its worst item.
- A job that ran OK has a green edge and badge; a group only when every item is OK.
- A job that is switched off or has not had its first run can be written as `{"ok": null, "state": "off", "words": "Turned off by owner"}` (or `"waiting"`): the words are shown in a neutral badge and it is not under Needs attention. A job that has not run yet can also give the time of its first run as `"due": <Unix time in seconds>`; its log pop-up then says when it is due.
- A job with no log says why: turned off, not run yet, ran OK with no output, or (when none of those applies) the log has not been collected yet.
- A job that is not in the file, or a file that is missing, unreadable or more than 3 hours old, is "Not checked", never OK.
- Failed and missed jobs, and a file that has gone old or cannot be read, show under Needs attention. No alerts are sent.

Every API route, who may call it and what it does is listed in [docs/api.md](docs/api.md).

A restore test recorded by hand on the Backups tab (**Record a test**, signed in) is kept in `restore_tests.json` next to `app.py` (not committed), with the name of the person who saved it. The newer of that record and the one in `job-status.json` is shown. A damaged file shows "Restore test not read" and is not overwritten.

## Bookmarks
![Bookmarks tab with sample data](docs/screenshots/bookmarks-dark.png)

Also: [light](docs/screenshots/bookmarks-light.png), [phone dark](docs/screenshots/bookmarks-phone-dark.png), [phone light](docs/screenshots/bookmarks-phone-light.png).

- Settings: [dark](docs/screenshots/settings-dark.png), [light](docs/screenshots/settings-light.png), [edit form dark](docs/screenshots/settings-edit-dark.png), [edit form light](docs/screenshots/settings-edit-light.png), phone: [dark](docs/screenshots/settings-phone-dark.png), [light](docs/screenshots/settings-phone-light.png), [edit form dark](docs/screenshots/settings-edit-phone-dark.png), [edit form light](docs/screenshots/settings-edit-phone-light.png).

Links come from `bookmarks.json` next to `app.py`. Start from the example:

```sh
cp bookmarks.example.json bookmarks.json
```

You can then edit them in the **Settings** tab (`/#settings`) or in the file. The file is read each time the tab opens, so reload the page after editing it by hand; no restart is needed. Git ignores it. Without the file the tab says "No bookmarks yet". A mistake in it shows a message on that tab that says what to fix. Infrastructure keeps working either way.

| Field | Meaning |
|---|---|
| `hosts` | Optional. Names for addresses, for example `"media": "192.0.2.20"`. Write `{media}` in a `url` or `address` to use it, so moving a machine is a one-line edit. A name that is not listed is an error. Settings keeps the `{name}` as written when you edit a link. |
| `groups[]` | `name` and `links`. Shown in file order. |
| `groups[].links[]` | `name` and `url`, plus optional `note` (what it is for), `fallback` (a direct address such as `https://192.0.2.10:8443`, see below), `mark` (1 to 3 characters, made from the name if left out), `icon` (a built-in icon name or an uploaded image file), `icon_dark` (a second image for the dark theme), `backing` (`light`, `dark` or `fill`: what is behind an image) and `check` (`false` turns off the online check for this link). |
| `services[]` | Optional. `name`, `address` and optional `note` and `check`, for services without a web page. Shown as text, not links, and checked by opening a connection to the address. |

Only full `http://` and `https://` addresses work, without a user name or password in them. Anyone who can open the dashboard can read the list, so do not put secrets in it.

**Online status.** The server checks each saved address about once a minute, in the background and in parallel, with a short timeout.

- Opening the page never waits for a check, and several open browsers do not cause more checks.
- Any HTTP reply, including 401, 403 or 5xx, means **Online**. Two failed checks in a row mean **Not answering**. `"check": false`, or no result yet, means **Not checked**.
- A link with a `fallback` is checked at the fallback address, because the dashboard host may not resolve a name such as `.lab`.
- Redirects are not followed, bodies are not read, and no credentials or cookies are sent. Self-signed certificates are accepted for this check only.
- Background services are checked by opening a TCP connection.

**Settings** (`/#settings`) adds, edits, deletes (with a confirm step) and reorders links, groups, machines and services, moves a link to another group, picks a built-in icon or uploads an image, and downloads or restores a backup.

- Saves are atomic, keep the previous version as `bookmarks.previous.json`, and are refused with a clear message if another tab saved first.
- `icons/` holds uploaded images; both sit next to the app and survive upgrades.

**Fallback addresses.** A link can have a `fallback`: its direct address, for when the name does not open, for example `https://192.0.2.10:8443`.

- A card with a fallback shows an **i** button with the address and a copy button.
- The **Use fallback addresses** switch in the Bookmarks toolbar opens the fallback instead of the name; the choice is kept per browser and is off by default.
- The same `{name}` host placeholders work, and a bad fallback is refused with the same message as a bad `url`. Links without a fallback are unchanged.
- Compact view shows the main address in its **i** pop-up only.

Keys: `/` goes to search, `Enter` opens the first match, `Esc` clears.

## Smart home
![Services tab with sample data: cards side by side](docs/screenshots/services-grid.png)

Services cards sit side by side, one column on a phone. Each card has a refresh icon and a hide icon in its corner; a hidden card keeps only its name and a show icon. Also: [900 px light](docs/screenshots/services-grid-900.png), [phone](docs/screenshots/services-grid-phone.png).

**Internet outages (Services):** off unless **Internet check addresses** is set in Settings, Services (up to 5 host names or IPv4 addresses, comma separated).

- While set, the server makes one TCP connection to each address on port 443 every minute and nothing is sent.
- One address failing is not an outage; an outage starts when every address has failed in two rounds in a row, and ends at the first round in which one answers.
- Only the start and end times are stored, in `internet-outages.db` next to the app (not committed), for 30 days. `GET /api/internet-outages` needs sign-in.
- Run the checks with `python3 tools/browser_check.py internet-outages` and the unit tests with `python3 -m pytest tests/test_internet_outages.py`.

**Trend lines (Services):** the NZBGet download speed, the internet speed tests, the Sonarr/Radarr imports and the Calibre book count are drawn as dashed lines from a small history the dashboard keeps itself.

- A background job reads these cards every 5 minutes and stores only the numbers (no secrets, titles or file names) in `service-history.db` next to the app, which is not committed. It keeps 30 days of readings.
- Each card says how many readings its line uses, and shows "Needs stored history" until it has two. Stale or failed reads are not stored.
- `GET /api/service-history` returns the kept numbers and needs no sign-in, like the other Services cards.
- A **Trend lines** switch at the top of the Services tab (on by default) hides them and their text; the choice is kept on this device, and the history is still collected while it is off.
- Run the checks with `python3 tools/browser_check.py service-trends trend-switch` and the unit tests with `python3 -m pytest tests/test_service_history.py`.

![Smart home tab with sample data](docs/screenshots/smart-home-dark.png)

Also: [light](docs/screenshots/smart-home-light.png), [phone dark](docs/screenshots/smart-home-phone-dark.png), [phone light](docs/screenshots/smart-home-phone-light.png).

The **Smart home** tab (`/#home`) shows a Home Assistant home: a summary (needs a look, who is home, alarm, weather), a card per room with temperature, humidity and controls, and a "whole house" column. It is hidden when Home Assistant is not configured.

**Make a token.** In Home Assistant, open your profile, then **Security**, then **Long-lived access tokens**, and create one for this dashboard. Put it in `.env` together with the address:

```sh
HA_URL=http://192.0.2.30:8123
HA_TOKEN=the-token-you-just-made
```

A Home Assistant token is not read-only: it can do anything your user can. That is why the dashboard only offers a fixed set of actions, and only on the items listed in `smarthome.json`. The token stays on the server: it is never sent to the browser, logged, or put in an error message.

**Write smarthome.json.** Copy the example and edit it:

```sh
cp smarthome.example.json smarthome.json
```

| Field | Meaning |
|---|---|
| `ha_link` | Optional. The address behind "Open Home Assistant". |
| `rooms[]` | `name`, plus optional `temperature` and `humidity` sensor entities. Every item belongs to a listed room. |
| `items[]` | `id` (lowercase letters, digits and `-`, unique), `name`, `room`, and `entity`. Optional `modes` (air con modes to offer, default off, heat, cool; `[]` means no mode buttons, only a heating target), `power` (`true` on a media player such as a TV: one on/off switch instead of play and volume), `min`, `max` and `step` for a heating target when Home Assistant does not report them. |
| `people[]`, `alarm`, `weather`, `internet[]`, `whole_house[]` | Readings shown, never controlled: `entity`, optional `name`, `unit`, `group` (a card in the whole-house column) and `words` (for example `{"on": "Online"}`). `alarm` is shown only, with no button. An `internet` reading in `ms` of a minute or more is what a speed test stores when it gets no ping reply, so it shows as "not measured". |

**Climate dials.** Heating and air conditioning show as a dial with the state in words (Off, Idle, Heating, Cooling), a dot for the set point and minus and plus buttons. A unit that is not responding says so and has no set-point buttons. Switches read On or Off.

What a device can do depends on its Home Assistant type: lights and switches on and off, scenes activate, heating and air con change mode and target, media players play, pause and change volume, or switch on and off with `"power": true`. Sensors, the alarm, people and weather are shown only.

**Switching a TV on.** Home Assistant can usually switch a TV off, but needs Wake on LAN to switch it on.

- Until that is set up the tab shows a plain "Off" for a TV that is off.
- In Home Assistant, add `wake_on_lan:` to `configuration.yaml`, then an automation with the TV's own "turn on" trigger (for example `webostv.turn_on` or `samsungtv.turn_on`) that calls `wake_on_lan.send_magic_packet` with the TV's MAC address. The TV's own network standby setting must be on too.

If Home Assistant is unreachable, refuses the token, or the file has a mistake, the tab says which, the controls are off, and the other tabs keep working. State is fetched by the server, with a short timeout and a brief cache, so several open browsers do not multiply requests.

**Anyone on your network can use these controls.** Signing in with a PIN does not guard them; it only limits Settings and People to admins.

## Over-time charts

Click a Host card (CPU, memory or disk) or a VM row to open its history. Buttons in a row keep their own job. The chart pop-up shows CPU %, memory %, disk and network over 1 h, 24 h or 7 d, refreshes every 5 s, and has **Download CSV** (UTC times, units in the header).

- The figures come from Proxmox's own history, so nothing is saved on this machine. The 1 h and 24 h views have 1-minute points; the 7 d view has 30-minute points.
- The host's disk chart shows **I/O wait** (%), because Proxmox does not keep a host disk rate. VM disk and network are MB/s, 1 MB = 1,000,000 bytes.
- A gap means no data, not zero. A stopped VM shows "no data" for its charts.
- No new permission: the same read token and Sys.Audit as the other figures.

## Sign-in and People

People sign in with a 4-digit PIN on this device. The choice stays until **Switch person**.

- **Admins** change Settings and People: bookmarks, icons, backups, restore, and the People list.
- **Members** use the dashboard and its VM, container and Smart home controls, but cannot change Settings or People.
- A PIN keeps out people who only glance at the screen. It is not a password. After 5 wrong PINs for a person, tries wait 1 minute, doubling up to 15 minutes, which slows guessing.
- PINs are stored as salted hashes in `people.json` (the previous copy is `people.json.bak`). They are never shown or logged.
- Removing a person signs them out. Their events and chores stay, marked with their name.
- **First start:** with no admin, the dashboard prints a one-time setup code in the server log. Enter it on the dashboard to make the first admin. The code stops working once an admin exists.
- **All admin PINs lost:** on the server, in the install folder, run `python3 people_admin.py list` to see names, then `python3 people_admin.py reset-pin "Name"` (or `make-admin "Name"`). The PIN is typed at a hidden prompt. Restart the dashboard afterwards so old sign-ins end.

## Add to the home screen (phone app)

The dashboard can be installed like an app: it opens without the browser bar, and when the home network is out of reach it shows "You're not on the home network" instead of an error. Saved figures are never shown as live.

- **Needs https.** Installing does not work over plain `http`; on `http` a phone may only add a shortcut. Use the https address set up for the dashboard, with the lab certificate trusted on the phone.
- **iPhone (Safari):** open the dashboard, tap Share, then Add to Home Screen. Trust the lab root certificate under Settings > General > About > Certificate Trust Settings first.
- **Android (Chrome):** open the dashboard, tap the menu (three dots), then Install app (or Add to Home screen). The lab root certificate must be installed under Settings > Security.
- The service worker is only for https (or localhost) pages. It keeps the offline screen and its icon, never the `/api/` answers.

## Setup
Needs Python 3.10 or newer (tested on 3.10, 3.11 and 3.13).

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env        # then edit .env; never commit it
python -m pytest            # unit tests, no network needed
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Settings come from `.env` (or the environment). The app looks for `HOMELAB_ENV_FILE`, then `.env` next to `app.py`, then `/opt/homelab-dashboard/.env`. Nothing needs root to run locally.

| Variable | Meaning |
|---|---|
| `PVE_HOST` | Proxmox API address, for example `https://pve.example.com:8006` |
| `PVE_NODE` | Node name, for example `pve-node` |
| `PVE_TOKEN_ID` | API token id, for example `dashboard@pve!readonly-and-vm-ops` |
| `PVE_TOKEN_SECRET` | API token secret |
| `PVE_VERIFY_SSL` | `true` (default) checks the certificate. Set `false` only if `PVE_CA_FILE` is not possible. |
| `PVE_CA_FILE` | Optional. A PEM file with the CA certificate that signed Proxmox's certificate (see **Certificates** below). |
| `PVE_EXTRA_HOSTS` | Optional. More Proxmox hosts, comma-separated `name\|https://address:8006\|node\|tokenid`, for example `lab-b\|https://192.0.2.30:8006\|pve-b\|dashboard@pve!read`. Each host's token secret can be set on the Settings tab (admin only, write-only, same as the main token) or in `.env` as `PVE_TOKEN_SECRET_<NAME>` (name upper-cased, dashes as underscores). VMs from these hosts show their host name. Only VM list and VM start/stop/reboot use them for now; backups, guest memory and history stay on the main host. |
| `PIHOLE_HOSTS` | Optional. Pi-hole servers for the Pi-hole card, comma-separated `name\|https://address`, for example `home\|https://192.0.2.53`. Each server's API token goes in `.env` as `PIHOLE_TOKEN_<NAME>` (name upper-cased, dashes as underscores), or on the Settings tab as the write-only key `PIHOLE_TOKEN:<name>`. Read-only: the card shows ads blocked today, total queries and whether DNS is up. If a server cannot be read, its last good figures show as old data. The dashboard keeps one sign-in per server and signs in again only when the server ends the session. |
| `NTFY_URL` | Optional. ntfy server for down-service alerts, for example `https://ntfy.sh`. Set with `NTFY_TOPIC`. |
| `NTFY_TOPIC` | Optional. The topic that alerts go to. Treat it as a secret on public ntfy.sh: anyone who knows it can read the alerts. |
| `NTFY_TOKEN` | Optional. Access token that can publish to the topic only (`tk_…`), kept in `.env`. Not needed for an open topic. |
| `PIHOLE_CA_FILE` | Optional. Full path to a PEM file with the CA certificate that signed a Pi-hole's `https://` certificate, for a private CA. The file is read on each refresh, so a corrected file needs no restart. Certificate checking stays on; there is no setting that turns it off. If the file cannot be read, each Pi-hole card says so and shows no new figures. |

**Data backup and restore (Settings, Clean-up and backups, admin only):** download one zip file with the people (PIN hashes), bookmarks, chores, calendar events, smart home, the restore test records (`restore_tests.json`), plus the saved settings for reference.

- Secrets (`secrets.db` and its key), sessions, logs, history and the certificate checker's memory (`certificates.json`) are left out. Keep the file private.
- To restore, choose the file: the page shows a preview (what is in the file and what the dashboard holds now) and changes nothing until you tick the confirm box.
- A file that is damaged, foreign, or holds a name outside the list changes nothing.
- Restore replaces the files it lists; settings are not re-applied, so enter them again on the Settings tab if needed.
**Pi-hole pair check (Services, under the Pi-hole cards):** read only.

- Each configured Pi-hole, token or not, gets one DNS question sent to its address on port 53 (a plain A question for `example.com`); a reply of any kind shows Answering, silence shows Not answering.
- With two or more Pi-holes, the blocklist size, version and local DNS record count are compared under Needs attention.
- A Pi-hole with no token shows as not checked, never as agreeing.
- The pair check appears once at least one Pi-hole has its token.
- The extra reads (`/api/info/version`, `/api/config/dns/hosts`, and the blocklist count in `/api/stats/summary`) are read from the Pi-hole v6 API; a figure a Pi-hole does not give shows as not read, never as zero.
| `LINUX_MACHINES` | Optional. Standalone Linux machines (not Proxmox guests), comma-separated `name\|user@address`, for example `pi-01\|labmon@192.0.2.21`. The dashboard runs only the forced `lab-report` command on each over SSH (key with `restrict,command="/usr/local/bin/lab-report",from="<dashboard IP>"`). Shows status, CPU, memory, root disk, temperature, uptime, failed services and pending updates, as cards like the VMs and LXCs in the Infrastructure tab (folded unless a machine needs attention); a value it cannot get shows as Not available. Setup steps: `docs/linux-machines.md`. |
| `MORNING_SUMMARY` | Optional. Morning summary by ntfy (needs `NTFY_URL` and `NTFY_TOPIC`): `off` (default), `attention` (one message a day only when something needs attention) or `always` (also an all-clear message). The text lists names and numbers only: certificates ending, storage over the warning level, and services that are down. Backups, disks and Linux machines are not in the message yet (they are read in the page only). |
| `MORNING_SUMMARY_TIME` | Optional. The time of the morning summary, `HH:MM` in local time. Default `07:30`. |
| `LINUX_VM_LINKS` | Optional. Links a physical Linux machine to its VM when the names differ, comma-separated `machine=VM name`, for example `pi-01=homelab-pi`. Names that match are linked without this. The Linux machine's readings then show inside its VM card ("Inside the VM"). |
| `LINUX_WAKE_MACS` | Optional. Wake-on-LAN for Linux machines, comma-separated `name=MAC`, for example `pi-01=00:00:5E:00:53:01`. The name must be listed in `LINUX_MACHINES`. An admin sees a **Send wake packet** button on an unreachable machine that has a MAC; after a confirm step the server sends one magic packet as a UDP broadcast on the local network (port 9) and logs who sent it. The card then says "sent", not "awake": the packet is not checked. Empty turns Wake off. |
| `HOST_REPORT_DIR` | Optional. Folder with the hourly copy of the host health report: `last-status.json` and `report/index.html`. Default `/var/lib/homelab-dashboard/monitor-copy`. The dashboard only reads these files and never writes them. Shown as **Hourly checks** on the Infrastructure tab (signed in). See the section below. |
| `NZBGET_URL` | Optional. Address of the NZBGet server for the NZBGet card, for example `https://192.0.2.60:6789`. Read-only: the card shows download speed, queue size and time left. |
| `NZBGET_USERNAME` | Optional. The NZBGet login for the card. Use the restricted (read-only) account. |
| `NZBGET_PASSWORD` | Optional. The password for `NZBGET_USERNAME`. It stays on the server and is never shown on the page. If the server cannot be read, the last good figures show as old data. |
| `SONARR_URL` | Optional. Address of Sonarr for the Sonarr card, for example `https://192.0.2.61:8989`. |
| `SONARR_API_KEY` | Optional. Sonarr's API key, from its Settings > General page (path to confirm on your version). Kept on the server, never sent to the page or put in a URL. The key can control Sonarr: the Arr APIs have no read-only key. |
| `RADARR_URL` | Optional. Address of Radarr, for example `https://192.0.2.62:7878`. |
| `RADARR_API_KEY` | Optional. Radarr's API key, same rules as `SONARR_API_KEY`. |
| `BINDERY_URL` | Optional. Address of Bindery (the book manager that replaces Readarr) for the Bindery card, for example `https://192.0.2.70:8787`. The card is read-only. |
| `BINDERY_API_KEY` | Optional. Bindery's API key, same rules as `SONARR_API_KEY`. The key can control Bindery; the card only reads. The card's reply shapes are not yet checked against a real Bindery install. |
| `PLEX_URL` | Optional. Address of the Plex Media Server for the Plex card, for example `https://192.0.2.63:32400`. Read-only: streams, viewers and library sizes. |
| `PLEX_TOKEN` | Optional. A Plex token from the server owner's account. Kept on the server, sent only in a header, never shown on the page. A token from the owner's account can see wide account data. |
| `JELLYFIN_URL`, `JELLYFIN_API_KEY` | Optional. The Jellyfin card: streams, who is watching, library counts. The API key has admin rights in Jellyfin. |
| `QBITTORRENT_URL`, `QBITTORRENT_USERNAME`, `QBITTORRENT_PASSWORD` | Optional. The qBittorrent card: speed and queue. The card is hidden until all three are set. This login has full control; the dashboard only reads. |
| `CALIBRE_URL`, `CALIBRE_USERNAME`, `CALIBRE_PASSWORD` | Optional. The Calibre card: library size and recent additions, from the calibre Content server (not Calibre-Web). Leave user and password empty if accounts are off. |
| `MUSICASSISTANT_URL`, `MUSICASSISTANT_TOKEN` | Optional. The Music Assistant card: what is playing and connected players. Long-lived tokens expire after a year. |
| `PODMAN_HOSTS` | Comma-separated `name:user@address` pairs, for example `container-host-a:deploy@192.0.2.10` |
| `VM_MEMORY_HOSTS` | Optional. Comma-separated `vmid:host-name` pairs, where the host name is one of the `PODMAN_HOSTS` names, for example `111:container-host-a`. Those VMs' memory is read over SSH from inside (see **Memory** above). The link is explicit and never matched by name. |
| `BACKUP_WARN_DAYS`, `BACKUP_BAD_DAYS` | Optional. Days after which a VM's last good backup turns amber (default 2) and red (default 7). |
| `BACKUP_SKIP_VMS` | Optional. Comma-separated VM IDs that are not backed up on purpose, for example `101,112`. |
| `STORAGE_WARN_PCT`, `STORAGE_BAD_PCT` | Optional. Storage percentage used at which it is listed as full in the summary (default 90) and as critical (default 95). |
| `STORAGE_SILENT` | Optional. Storage names not to warn about, comma-separated (for example a NAS that is meant to be full). |
| `MEMORY_WARN_PCT` | Optional. Memory percentage at which bars and the summary warn (default 90). |
| `CERT_CHANGED_NOTICE` | Optional. `all` (default), `unexpected` (only when the certificate authority changes) or `off`. |
| `CERT_SILENT` | Optional. Certificate names not to warn about, comma-separated, as the page shows them. |
| `CERT_WARN_DAYS`, `CERT_BAD_DAYS` | Optional. Days left on a certificate at which it turns amber (default 30) and red (default 7). |
| `ALLOWED_HOSTS` | Optional. Extra names you open the dashboard by, comma separated, for example `dashboard.example.com`. IP addresses and `localhost` always work. Anything else is refused, which also blocks DNS rebinding. Behind nginx, add the name your browser uses. |
| `HA_URL` | Optional. Home Assistant address, for example `http://192.0.2.30:8123`. |
| `HA_TOKEN` | Optional. A Home Assistant long-lived token. Without both `HA_URL` and `HA_TOKEN` the Smart home tab is hidden. |
| `DASHBOARD_READ_TOKEN` | Optional. A read-only token for lab scripts that read the VM list. Send it as `Authorization: Bearer <token>` on `GET /api/vms` only; it opens nothing else and cannot change anything. Use 24 characters or more, for example from `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`. Scripts that used to read `/api/vms` without a sign-in need it now. Also set on the Settings tab (Access and names); a saved value wins over `.env` and is write-only there. |
| `CLEANUP_OLD_DAYS` | Optional. Days before an unused image, a stopped container or a shut-off VM is flagged (default 30). |
| `IMAGE_UPDATE_CHECK` | Optional. `on` (default) checks container images about once a day against their registries; `off` turns the check off. Also set on the Settings tab (Hosts). |
| `CONTAINER_HISTORY_CAP_MB` | Optional. Size cap in MB for the container history file (`container-memory.db`), 20 to 10240, default 200. When the file is over the cap, the oldest points are removed first and the space is given back to the disk. Also set on the Settings tab (Hosts). |
| `CLEANUP_KEEP` | Optional. Comma-separated names to protect, written as the tables show them: an image as `docker.io/example/app` or `docker.io/example/app:1`, or a container, volume or VM name. Kept items are never flagged. |
| `CLEANUP_THROWAWAY` | Optional. Comma-separated VM names meant to be destroyed after a run. A shut-off one is flagged as still here. |
| `CLEANUP_PRUNE_NOTE` | Optional. A line shown at the top of Clean-up, for example what a scheduled prune on one host removes next. |
| `LIBVIRT_HOST` | Optional. SSH address of the host that runs the libvirt VMs, for example `deploy@192.0.2.12`. The SSH user must be able to read libvirt (the `libvirt` group). Empty hides the nested VM part. |

The container hosts must accept key-based SSH from the server (`BatchMode`, no password prompt).

### Config store (`config.db`)
The non-secret settings in the table above (Proxmox address, node, token id, hosts, thresholds, Home Assistant address, clean-up settings) live in `config.db`, a small SQLite file next to `app.py` with mode 0600 and git-ignored. Tokens and passwords are kept apart, in `secrets.db`; see **Tokens** below.

- **First start:** the values from `.env` are copied into `config.db`. Your `.env` is never changed and stays as the fallback.
- **After that:** a value in `config.db` wins over `.env`. Editing `.env` later does not change a setting that is already in the database.
- **History:** every write keeps the old and new value, the source and who made it (`history` table).
- **If the database cannot be read:** the dashboard keeps running on `.env` alone and shows a red line under the header. The details go to the server log.
- `CONFIG_DB` (optional) moves the file, for example `CONFIG_DB=/var/lib/homelab-dashboard/config.db`.
- Back up `config.db` with the rest of the dashboard files. It holds no secrets.
- **Stays in `.env` on purpose (not on the Settings tab):** values the app needs before it can open its settings or files: `HOMELAB_ENV_FILE`, `HOMELAB_DATA_DIR`, `CONFIG_DB`, `SECRETS_DB`, `SECRETS_KEY_FILE`, `CREDENTIALS_DIRECTORY` (where the secret key is kept). `HOST_REPORT_DIR` (the folder the hourly host-report copy writes to) is also env-only, because it is a path on the server's disk that the copy job uses. All of them are shown here, not hidden.

**Settings tab (admin only):** the Settings tab lists the non-secret settings above. Each one can be changed in the browser.

- Values are checked before saving (for example, a clean-up age must be a whole number of days from 1 to 3650).
- Warn days must be below the red days for backups, and above them for certificates.
- "Reset to .env" removes the saved value so the `.env` value applies again. Every change is written to the history table.
- The tab is split into groups (a side list on a wide screen, a row of buttons on a phone): Services, Proxmox hosts, Container hosts, Smart home, Thresholds, Down alerts, Access and names, Bookmarks and display, People and family, and Clean-up and backups.
- Each service shows what it drives, whether its token is set, and what the last read of its card said.
- There is no separate tokens page: each token is with its service, see **Tokens** below.

**Suggested addresses:** when the Plex, Sonarr, Radarr or Speedtest Tracker address is empty, Settings can show a matching address from your bookmarks. The button only fills in the field, so nothing is saved until you press Save, and an address you already set is never replaced.

- Changes to `HA_URL` and `ALLOWED_HOSTS` need a restart of the service to take effect; the tab says so next to them.
- If `config.db` cannot be read or written, the tab shows the error and the settings cannot be changed until it is fixed.

**Upgrading to the config store:** copy the new `config_store.py`, `app.py`, `static/index.html` and `.gitignore` (or add `config.db*` to it yourself), then restart. The first start creates `config.db`. To go back, stop the service and restart the previous version: it reads `.env` as before.

**New files:** `config_store.py`, `config_fields.py`. Changed: `app.py`, `static/index.html`, `tests/conftest.py`, `tests/test_site_guard.py`, `.gitignore`, `.env.example`, `README.md`. New tests: `tests/test_configstore.py`, `tests/test_config_settings.py`.

### Tokens (`secrets.db`)
The service tokens and passwords can be set on the Settings tab (admin only) instead of `.env`: the Proxmox token secret (`PVE_TOKEN_SECRET`, and `PVE_TOKEN_SECRET:<host>` for each extra Proxmox host), the Home Assistant token (`HA_TOKEN`), Plex (`PLEX_TOKEN`), Jellyfin (`JELLYFIN_API_KEY`), qBittorrent (`QBITTORRENT_PASSWORD`), Calibre (`CALIBRE_PASSWORD`), Music Assistant (`MUSICASSISTANT_TOKEN`), NZBGet (`NZBGET_PASSWORD`), Sonarr (`SONARR_API_KEY`), Radarr (`RADARR_API_KEY`), Bindery (`BINDERY_API_KEY`), ntfy (`NTFY_TOKEN`), Speedtest Tracker (`SPEEDTEST_TRACKER_TOKEN`) and each Pi-hole (`PIHOLE_TOKEN:<name>`).

- **Write-only:** the page shows "Set" or "Not set", the source, and who changed it and when. It never sends a value back, and a saved value cannot be read again, only replaced or removed.
- **Stored** in `secrets.db` next to `app.py`, mode 0600, git-ignored, separate from `config.db`. `SECRETS_DB` (optional) moves it. The history records saves and removals with who and when, never the value.
- **Encrypted when a key is set** (AES-256-GCM). Without a key, values are stored as they are and the page says so. Either way, someone who owns the host or controls the app can read them; encryption protects a copied database or backup.
- **Test** checks a token against Proxmox (reads the node status) or Home Assistant (reads its state list) without saving it. Proxmox needs `PVEAuditor`; add `VM.PowerMgmt` only if VM actions stay on.
- **Saved values win over `.env`** and apply at once. Removing a saved value brings back the `.env` value, if one is set.
- The page offers the token fields only over HTTPS or from a LAN address. The server does not check this, so open the dashboard that way.
- Do not put tokens in screenshots, tests or backups. `secrets.db` is not part of the bookmarks backup.

#### Turning encryption on

1. Back up `secrets.db`. That copy is unencrypted, so keep it safe and delete it once all is well.
2. Make the key: `sudo mkdir -p /etc/homelab-dashboard && sudo .venv/bin/python tools/make_secrets_key.py /etc/homelab-dashboard/secrets.key`. Keep a copy somewhere else, such as a password manager. Losing it means entering every token again.
3. In the systemd unit, remove the `#` before `LoadCredential=`. Elsewhere, set `SECRETS_KEY_FILE` to the key's path (in the process environment, not in `.env`).
4. Run `pip install -r requirements.txt`, then `systemctl daemon-reload` and restart.

On that start, saved tokens are encrypted, and tokens in `.env` are copied in once. From then on the saved copy wins over `.env`: the Settings tab says which are "also still in .env", and you remove those lines yourself. A token you have removed on the page is never imported again. If the key is missing or wrong, the page says so, nothing can be saved, and only `.env` tokens are used.

If tokens ever left this machine in an unencrypted copy, replace them.

### Certificates
A new Proxmox signs its own certificate, so other machines do not trust it. Trust it rather than switching the check off: with the check off, another machine on the network could pose as Proxmox and collect the token.

1. Copy `/etc/pve/pve-root-ca.pem` from the Proxmox host to the dashboard server, for example to `/opt/homelab-dashboard/pve-root-ca.pem`. It is a public certificate, not a key.
2. In `.env`, set `PVE_CA_FILE=/opt/homelab-dashboard/pve-root-ca.pem` and `PVE_VERIFY_SSL=true`.
3. Make sure `PVE_HOST` uses the node's name or address that is on its certificate, then restart the dashboard.

Home Assistant over `https://` needs a certificate from a public authority, such as Let's Encrypt, and `HA_URL` must use the name on it. For a private CA, set `SSL_CERT_FILE` in `.env` to a PEM file that holds it (this works with the systemd unit, and replaces the built-in list of public authorities).

### When something cannot be read
Each error says the likely cause and one fix, for Proxmox, each container host and Home Assistant on its own: name not found, connection refused, no answer in time, certificate not trusted or expired, token refused, permission missing, or an unexpected reply.

- "This page can't reach the dashboard server" is a different fault: the browser cannot reach the dashboard itself.
- The fuller reason is in the server log (`journalctl -u homelab-dashboard`), without tokens.

## Permissions (least privilege)
Give the API token only what each panel needs.

| Panel | Proxmox permission | Without it |
|---|---|---|
| VM Hosts, VMs list, disks, backup age | `Sys.Audit` on the node (PVEAuditor role) | 403 names `Sys.Audit`; that panel shows an error |
| Storage space | `Datastore.Audit` on `/storage` | Storage lists only the pools it can audit. An empty list says so and names the permission. |
| VM start, reboot, shutdown | VM power permission (`VM.PowerMgmt` on the VM) | 403 names the permission |

Wear and health are shown only where Proxmox returns them. Wear is shown as Proxmox reports it; check its meaning on your hardware. Serial numbers are shown in the disk panel.

## Deploy
1. Copy every `.py` file next to `app.py`, `static/`, `tools/`, `requirements.txt`, the `.env` and, if you use them, your `bookmarks.json`, `icons/` and `smarthome.json` to `/opt/homelab-dashboard/`. Upgrades do not touch `bookmarks.json`, `icons/` or `smarthome.json`.
2. Create the venv there: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`.
3. Install the unit: `cp homelab-dashboard.service /etc/systemd/system/ && systemctl daemon-reload && systemctl enable --now homelab-dashboard`.
4. The service listens on `127.0.0.1:8000`, so other machines cannot reach it directly. Put a reverse proxy on the same machine in front of it. For example, in an nginx `server` block:

   ```nginx
   client_max_body_size 9m;   # a bookmarks backup with icons can be up to 8 MB
   location / {
       proxy_pass http://127.0.0.1:8000;
   }
   ```

   Without the `client_max_body_size` line nginx refuses uploads and restores over its 1 MB default.
5. Check: `systemctl status homelab-dashboard`, `curl http://127.0.0.1:8000/` on the server, then open the proxy's address in a browser.

### Loading links and icons on the server
Settings works in the browser. To fill in many links or icons at once, use `tools/load_icons.py` (Python standard library only). It signs in as an admin, so it needs that person's name and PIN. Write a small `icons.json` next to the images:

```json
{
  "Example music": "music",
  "Example player": "player.png",
  "Example books": { "icon": "books-blue.png", "icon_dark": "books-white.png", "backing": "dark" }
}
```

`icon` is either a built-in icon name or an image file next to `icons.json` (PNG, JPG or WebP, up to 256 KB). `backing` is `light`, `dark` or `fill` (none); leave it out to let the page choose. Then run:

```sh
python3 tools/load_icons.py icons.json --person Owner --dry-run   # check names and files, change nothing
python3 tools/load_icons.py icons.json --person Owner --url http://127.0.0.1:8000
```

`--person` is the admin's name (or person id) as shown on the sign-in page. The tool then asks for that person's PIN at a hidden prompt; the PIN is not stored or printed, and the tool signs out when it finishes. A wrong PIN or a person who is not an admin stops it with nothing changed.

Links that are not listed stay as they are, and running it twice changes nothing. Uploaded images end up in `icons/` next to `bookmarks.json`. You can also upload one image at a time through Settings, or send it to `POST /api/icons`.

The proxy adds no sign-in unless you set one up, so the warning at the top still applies.

**Upgrading without a reverse proxy:** the unit used to listen on every network address (`0.0.0.0`). With the new unit, `http://<server>:8000/` stops answering from other machines. Set up a proxy first, or change `--host` in your copy of the unit if you accept the risk.

**Upgrading from an earlier version:** `PVE_VERIFY_SSL` now defaults to `true` (the old default was `false`). Before you restart, check your `.env`. If Proxmox uses a self-signed certificate and you have not fixed that, set `PVE_CA_FILE` (see **Certificates**) or, if that is not possible, `PVE_VERIFY_SSL=false`, or the dashboard will lose its Proxmox connection.

**Upgrading from a version without `causes.py`, `backups.py`, `certificates.py` or `container_cpu.py`:** copy the new files as well, or the dashboard will not start.

**Upgrading from the version without Settings:** copy the new `bookmarks.py` and `tools/` as well, keep your `bookmarks.json` and `icons/` unchanged, and restart.

- Old files without `icon`, `icon_dark`, `backing` or `check` still load.
- If you reach the dashboard by a name rather than an IP address, add that name to `ALLOWED_HOSTS` in `.env` before you restart, or it will refuse the request.
- The first save makes `bookmarks.previous.json`, a copy you can go back to from Settings.

**Upgrading from the version without Smart home:** copy the new `smarthome.py` as well, keep your `bookmarks.json`, `icons/` and `smarthome.json`, and restart. Nothing new must be installed. If you do not want the Smart home tab, leave `HA_URL` and `HA_TOKEN` out of `.env` and it stays hidden.

**Upgrading to Clean-up candidates:** copy the new `cleanup.py` and `static/index.html` as well, and restart. Nothing else must be installed. Without `LIBVIRT_HOST` the nested VM part stays hidden.

**Upgrading to the disk forecast:** copy the new `diskforecast.py` as well, or the dashboard will not start.

## Rollback
1. Keep the previous `app.py` and `static/` copied aside before deploying.
2. Put them back, then `systemctl restart homelab-dashboard`.
3. Or check out the previous commit on `main` and redeploy the same way.

## Limits and not yet done
- **A recent backup is not proof that it restores.** Try a restore now and then.
- Backup age knows only what is in this node's task history. It cannot see that a backup file was deleted later, backups made by another node, or backups older than the history Proxmox keeps. A new VM that reuses an old VM ID is credited with the old VM's backups.
- An end date says when a certificate runs out, not that the page is genuine. The dashboard reads certificates without trusting them, and "known authority" means one that this server knows, which can differ from your browser.
- `certificates.json`, next to `bookmarks.json`, remembers the last certificate seen. Without it, a change since the last check is not noticed.
- PIN sign-in only separates admins from members. There are no passwords and no HTTPS in the app. Put it behind a trusted network or a reverse proxy with authentication if you ever need it wider.
- The online check is a plain HTTP request or TCP connection: it says a service answers, not that it works.
- The Smart home tab has no PIN gate: anyone on the network can use its controls. The alarm is shown only. It depends on Home Assistant being reachable, and shows what Home Assistant reports, not what the device really did.
- Temperature and SMART details are not read: Proxmox needs a wider permission than this dashboard has. The disk forecast was tested on sample figures only, not on a real Proxmox.
- **Clean-up candidates:** volume size and snapshot size are not reported (they need extra reads that v1 leaves out), so the host totals come from podman. Last use is not known; ages are build or exit times.
  - A stopped VM's off time is the last change to its QEMU log (`/var/log/libvirt/qemu/NAME.log`), which needs read access and is an approximation. Last start is not read.
  - An orphan volume can be a backing file of another disk, so check snapshot chains before any delete.
  - Podman's JSON fields were checked against podman 5.7 on one machine only, and nothing was run on the hosts being listed.
- Containers with auto-remove (`--rm`) disappear from the list when stopped. That is how Podman works.
- Not tested live: the real disk and storage lists, and real container host output. The tests use sample data and a fake SSH runner.

## Layout
- `app.py`: API (FastAPI). `config_store.py`: the settings database (`config.db`) and the copy from `.env`.
  - `bookmarks.py`: the bookmarks file, icons and status checks. `backups.py`: how old each VM's last good backup is. `certificates.py`: end dates and signers of certificates. `container_cpu.py`: how busy each container is now. `cleanup.py`: clean-up candidates, read only. `diskforecast.py`: when disks and pools will be full.
  - `smarthome.py`: the Home Assistant client, `smarthome.json` and the allowed actions.
  - `static/index.html`: the whole page (no build step, no external scripts).
- `bookmarks.example.json`, `smarthome.example.json`: sample files, also used for the screenshots.
- `tests/`: unit tests with a fake Proxmox and fake SSH, plus static page checks.
- `tools/browser_check.py`: opens the page in headless Chromium with `tools/sample_data.py` and checks it. Run with `python3 tools/browser_check.py`.
  - Run one group with `python3 tools/browser_check.py smarthome` (the Smart home tab, including the climate dials).
  - Run the Settings card-address suggestions with `python3 tools/browser_check.py address-suggest`.
  - Run the Services charts with `python3 tools/browser_check.py service-charts` (NZBGet, Sonarr/Radarr, Calibre and internet speed bars, desktop, light and phone).
  - Run the Home tab layout checks with `python3 tools/browser_check.py home-layout` (phone order, one-line labels, room cards at 1100 and 390 px).
  - Run the Linux machine trend lines with `python3 tools/browser_check.py linux-trends` (CPU and memory per machine, the switch, desktop and phone).
  - Run the morning summary settings check with `python3 tools/browser_check.py morning-settings`.
  - Unit tests: `python3 -m pytest tests/test_morning_summary.py`.
- `tools/load_icons.py`: gives many links their icons in one go on the server.
