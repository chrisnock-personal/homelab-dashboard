# API reference

Every route the dashboard serves under `/api/`. Paths are as the server registers them; `{name}` is a path value. Sample data only in the examples.

**Who may call it**

| Who | Meaning |
|---|---|
| Public | No sign-in needed. Only the sign-in and first-admin routes and the names list for the sign-in picker. |
| Signed in | Anyone with a sign-in on this device. |
| Owner or admin | A signed-in person may change only their own items; an admin may change any. |
| Admin | Only a signed-in admin. |

Three rules apply to every route:

- A request from another web site is refused (403) before any sign-in check (the site guard).
- A route that is not Public answers 401 `Sign in to see this.` when nobody is signed in, with one exception below.
- The read-only token (`DASHBOARD_READ_TOKEN`, 24 characters or more) opens exactly one read: `GET /api/vms`. No other route accepts it.

The API reference pages (`/docs`, `/redoc`, `/openapi.json`) also need a sign-in.

## Sign-in and setup

| Method | Path | Who may call it | What it does |
|---|---|---|---|
| GET | `/api/session` | Public | Who is signed in on this device, or none. `setup_needed` is true only while no admin exists. |
| POST | `/api/session` | Public | Signs a person in. Body: `{"id": "...", "pin": "1234"}`. Wrong PINs slow down further tries for that person. |
| DELETE | `/api/session` | Public | Signs this device out (switch person). |
| POST | `/api/setup` | Public | Makes the first admin. Needs the one-time code from the server log; works only while no admin exists. |
| GET | `/api/people/public` | Public | Names and colours only, for the sign-in picker. No PINs or hashes. |
| GET | `/api/people` | Admin | The people list. |
| POST | `/api/people` | Admin | Adds a person. |
| PATCH | `/api/people/{person_id}` | Admin | Changes a person. |
| DELETE | `/api/people/{person_id}` | Admin | Removes the person and signs them out. Their past events and chores stay, marked with their name. |
| POST | `/api/people/{person_id}/pin` | Admin | Resets a forgotten PIN. The person is signed out everywhere. |

## Settings and secrets

| Method | Path | Who may call it | What it does |
|---|---|---|---|
| GET | `/api/config/status` | Signed in | Whether the saved settings database is in use and readable. No values or paths. |
| GET | `/api/config/settings` | Admin | The non-secret settings, with where each value comes from. No tokens. |
| PUT | `/api/config/settings/{key}` | Admin | Saves one setting. |
| DELETE | `/api/config/settings/{key}` | Admin | Resets a setting to its `.env` value. |
| GET | `/api/config/secrets` | Admin | Write-only tokens: whether each is set, and who changed it. Never the values. |
| PUT | `/api/config/secrets/{key}` | Admin | Saves a token. The value is never returned. |
| DELETE | `/api/config/secrets/{key}` | Admin | Removes the saved token; the `.env` value applies again, if there is one. |
| POST | `/api/config/secrets/{key}/test` | Admin | Checks a token against Proxmox or Home Assistant. Nothing is saved; the value is not returned. |
| GET | `/api/config/export` | Admin | Downloads one file with settings, bookmarks and job definitions only, never tokens or passwords. |
| POST | `/api/config/import/preview` | Admin | Validates an export file and reports what would change. Nothing is written. |
| POST | `/api/config/import` | Admin | Applies a validated export file. Keeps a copy of the previous settings. |
| GET | `/api/retention` | Admin | For each stored data file: its age limit, size cap, size on disk and status. |
| GET | `/api/thresholds` | Signed in | The warning levels the summary and bars use. No secrets. |

## Proxmox: VMs, host and storage

| Method | Path | Who may call it | What it does |
|---|---|---|---|
| GET | `/api/vms` | Signed in (or the read token) | The main Proxmox host's VMs, then those of each extra host. Each row names its host. |
| GET | `/api/vms/host-errors` | Signed in | The extra hosts, whether they are checked yet, and the ones that failed. |
| POST | `/api/vms/{vmid}/{action}` | Signed in | Starts, stops, shuts down or reboots a VM. `action` is one of `start`, `stop`, `shutdown`, `reboot`. |
| GET | `/api/host` | Signed in | The Proxmox host's CPU, memory and disk figures. |
| GET | `/api/hosts` | Signed in | One row per Proxmox host (the main host, then each PVE_EXTRA_HOSTS host): its CPU, memory, disk and VM counts, or why it cannot be read. |
| GET | `/api/storage` | Signed in | The storage this token can audit. |
| GET | `/api/disks` | Signed in | Every disk Proxmox returns. |
| GET | `/api/disks/forecast` | Signed in | When the system disk and each pool will be full. Kept for 30 minutes. |
| GET | `/api/disks/smart` | Signed in | Temperature, power-on hours and error counts per disk. Kept for 30 minutes. |
| GET | `/api/history/host` | Signed in | The host's CPU, memory, I/O wait and network over the chosen window. |
| GET | `/api/history/vms/{vmid}` | Signed in | One VM's CPU, memory, disk and network over the chosen window. |
| GET | `/api/certificates` | Signed in | Days left on the Proxmox and https bookmark certificates, from the last daily check. |
| GET | `/api/certificates/download` | Signed in | The public certificate (PEM) read by the last daily check, for a page on the list. `chain=true` adds the certificates the server sent with it. |
| GET | `/api/local-ca/download` | Signed in | The local certificate authority (public root certificate only) as a DER `.crt` file. 404 when none is set. |
| PUT | `/api/local-ca` | Admins | Body `{"pem": "..."}`: save the public root certificate of the local authority. A private key, a non-authority certificate or more than one certificate is refused with 400 and nothing is written. |
| GET | `/api/backups` | Signed in | How old each VM's last good backup is, from Proxmox's backup tasks and logs. |

## Backups and jobs

| Method | Path | Who may call it | What it does |
|---|---|---|---|
| GET | `/api/jobs` | Signed in | The jobs in `backup_jobs.json`, with the results that can be read, and each job's restore test. |
| POST | `/api/jobs/restore-test` | Signed in | Records a restore test by hand for a listed backup job or item. The name is taken from the sign-in. |
| GET | `/api/jobs/{index}/log` | Signed in | The log of the newest run of a Proxmox job, or the saved log of a job without a source. A grouped job returns `items`, one saved log per item (#283). Secret-looking lines are removed. |
| GET | `/api/cleanup` | Signed in | Clean-up candidates, read only. Each host is read in parallel. |
| GET | `/api/containers` | Signed in | Each container host's last good list, refreshed in the background. `fresh=1` reads every host now. |
| GET | `/api/containers/{host_name}/{container_name}/logs` | Signed in | The recent log lines of one container. |
| POST | `/api/containers/{host_name}/{container_name}/{action}` | Signed in | Starts, stops or restarts one container. `action` is `start`, `stop` or `restart`. |
| GET | `/api/container-history` | Signed in | Memory, CPU, disk and network of one container over a range. |
| GET | `/api/linux-machines` | Signed in | Standalone Linux machines over SSH: status, figures and age. Not available is `null`. |
| GET | `/api/linux-history` | Signed in | The kept CPU and memory numbers of each Linux machine, 24 hours. |
| POST | `/api/linux-machines/{name}/wake` | Admin | Sends one magic packet to the machine's MAC. "Sent" does not mean "awake". |
| GET | `/api/host-report` | Signed in | The copied status of the hosts: state per host and its entries, and the age of the copy. |
| GET | `/api/host-report/page` | Signed in | The copied HTML report, sent with a policy that stops it running scripts. |

## Services and other sources

| Method | Path | Who may call it | What it does |
|---|---|---|---|
| GET | `/api/pihole` | Signed in | Blocked ads and queries today, and whether DNS is up, per Pi-hole. |
| GET | `/api/nzbget` | Signed in | Download speed, queue size and time left from NZBGet. |
| GET | `/api/arr` | Signed in | Queued and stuck downloads, imports and warnings from Sonarr and Radarr. |
| GET | `/api/bindery` | Signed in | Read-only. Queued and stuck downloads, missing books and health warnings from Bindery. Old figures are marked stale. |
| GET | `/api/updates` | Signed in | Read-only. How many packages the Proxmox host would upgrade, and how many are security updates. Nothing is installed or refreshed. Cached for five minutes. |
| GET | `/api/image-updates` | Signed in | Read-only. For each container host, whether each container's image has a newer digest in its registry. Uses one SSH call to read local image digests and one registry HEAD request per image; nothing is pulled or changed. Checked about once a day per host (failed hosts retry after an hour). Pinned and locally built images are not asked about. Turn off with `IMAGE_UPDATE_CHECK=off`. |
| GET | `/api/plex` | Signed in | Current streams and item counts per library from Plex. |
| GET | `/api/jellyfin` | Signed in | Read-only figures from Jellyfin, when it is configured. Old figures are marked stale. |
| GET | `/api/qbittorrent` | Signed in | Read-only figures from qBittorrent, when it is configured. Old figures are marked stale. |
| GET | `/api/calibre` | Signed in | Read-only figures from Calibre, when it is configured. Old figures are marked stale. |
| GET | `/api/music` | Signed in | Read-only figures from Music Assistant, when it is configured. Old figures are marked stale. |
| GET | `/api/speedtest-tracker` | Signed in | The newest internet speed test from Speedtest Tracker. |
| GET | `/api/github` | Signed in | Merges, pull requests and open issues across the owner's GitHub repos, read with the read-only GitHub token from Settings. |
| GET | `/api/internet-outages` | Signed in | Whether the line is up or down, and the outages of the last 30 days. |
| GET | `/api/service-history` | Signed in | Kept numbers for the Services trend lines. No secrets, titles or file names. |
| GET | `/api/alerts/history` | Signed in | Down and recovered alerts for the last 30 days, with failed sends and why. |
| POST | `/api/ntfy/test` | Admin | Sends one test message to the ntfy topic. The token is never returned. |
| GET | `/api/morning-summary` | Signed in | The morning summary setting and the last messages (names and numbers only). |
| GET | `/api/changes` | Signed in | What changed since the last visit: VMs and containers, backups, unreadable sources and service alerts. |

## Bookmarks and icons

| Method | Path | Who may call it | What it does |
|---|---|---|---|
| GET | `/api/bookmarks` | Signed in | The bookmarks file, read on every request. Status is the last result, never a new check. |
| PUT | `/api/bookmarks` | Admin | Saves the whole bookmarks file. Body: `{"revision": "...", "data": {...}}`. |
| GET | `/api/bookmarks/settings` | Admin | The file as written, with `{names}` not filled in, and the revision a save must send back. |
| GET | `/api/bookmarks/backup` | Admin | Downloads the bookmarks file. |
| POST | `/api/bookmarks/restore` | Admin | Restores a backup file. Also the way out when `bookmarks.json` is damaged. |
| POST | `/api/bookmarks/previous` | Admin | Goes back to the previous saved version. |
| GET | `/api/icons/{name}` | Signed in | One uploaded icon. |
| POST | `/api/icons` | Admin | Uploads an image. The server picks the file name from its content. |

## Chores and calendar

| Method | Path | Who may call it | What it does |
|---|---|---|---|
| GET | `/api/chores` | Signed in | The Monday-to-Sunday week that holds the date given (any day in it works). |
| POST | `/api/chores` | Admin | Adds a chore. |
| PATCH | `/api/chores/{chore_id}` | Admin | Changes a chore from this week onwards. Past weeks keep it as it was. |
| DELETE | `/api/chores/{chore_id}` | Admin | Removes a chore. |
| POST | `/api/chores/{chore_id}/done` | Owner or admin | Ticks a chore as done for a day. |
| DELETE | `/api/chores/{chore_id}/done` | Owner or admin | Unticks a chore for a day. |
| GET | `/api/chores/backup` | Admin | Downloads the chores file. |
| GET | `/api/calendar` | Signed in | One six-week grid, Monday first. Adds read-only Home Assistant calendar events when `HA_CALENDARS` is set. |
| POST | `/api/calendar/events` | Signed in | Adds an event. |
| PATCH | `/api/calendar/events/{event_id}` | Owner or admin | Changes an event. |
| DELETE | `/api/calendar/events/{event_id}` | Owner or admin | Removes an event. |
| GET | `/api/calendar/backup` | Admin | Downloads the calendar events file. |
| GET | `/api/calendar/sources` | Admin | Lists the Home Assistant calendars that can be picked, and the ones in use. |
| PUT | `/api/calendar/sources` | Admin | Replaces the Home Assistant calendars shown on the family calendar (calendar and person). Applies at once. |

## Smart home

| Method | Path | Who may call it | What it does |
|---|---|---|---|
| GET | `/api/smarthome` | Signed in | The page's view: rooms, items and a summary, with only the fields it needs. |
| POST | `/api/smarthome/{item_id}` | Signed in | Changes one item. Body: `{"action": "on", "value": ...}`. The entity and service come from `smarthome.json`, never from the page. |

## Activity and whole-dashboard backup

| Method | Path | Who may call it | What it does |
|---|---|---|---|
| GET | `/api/activity` | Admin | The action log, newest first: who did what. Dates are `YYYY-MM-DD`. |
| GET | `/api/backup/download` | Admin | One archive of the dashboard's data files. Secrets, sessions and logs are left out. |
| POST | `/api/backup/inspect` | Admin | Reads an archive and shows what a restore would do. Changes nothing. |
| POST | `/api/backup/restore` | Admin | Restores only the archive that was previewed (same checksum). Writes only if all checks pass. |

## Reference pages

These are not under `/api/`, but they list every route and need a sign-in:

- `/docs`, `/docs/oauth2-redirect`, `/redoc`: the interactive pages.
- `/openapi.json`: the machine-readable list.

A test (`tests/test_api_doc.py`) fails when an `/api/` route is added or removed without this file being updated.
