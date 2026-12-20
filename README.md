# Homelab dashboard

A small web page and API that shows a Proxmox VE node (host, VMs, disks, storage) and Podman containers on remote hosts. You can start, stop and restart VMs and containers, and read container logs. It opens on a Bookmarks tab with links to your other services; the rest is on the Metrics tab.

**Warning: there is no sign-in.** Anyone who can reach the port can stop VMs and containers. Run it only on a trusted network, and never expose it to the internet.

![Dark overview with sample data](docs/screenshots/overview-dark.png)

Screenshots use sample data with placeholder names and 192.0.2.x addresses. Light theme: [overview-light.png](docs/screenshots/overview-light.png). Phone width: [dark](docs/screenshots/phone-dark.png), [light](docs/screenshots/phone-light.png). Disk panel: [disk-detail-dark.png](docs/screenshots/disk-detail-dark.png).

## What it shows
The page has two tabs. The plain address opens [Bookmarks](#bookmarks). `/#metrics` opens **Metrics**, described here, and section links such as `/#disks` open Metrics at that section.

- **Needs attention** strip: memory at 90% or more, storage at 90% or more, disks that report a failed health, and container hosts or sections that are not answering.
- **Host overview**: CPU, memory, system disk, VM and container counts.
- **Physical disks**: every disk Proxmox returns (never a hard-coded list). Click a row for details. Missing values show as "not reported".
- **Storage space**: every storage pool the token can audit.
- **Virtual machines**: start, reboot and shut down, each with a confirm dialog.
- **Containers**: every container on each host, including stopped ones. Published ports are links. Start, restart, stop and logs, with a log viewer (pause, line count, refresh every 3 s).
- Filter for VMs and containers. The page refreshes every 10 seconds. Sections can be hidden and the choice is remembered.

Each data source loads and fails on its own. If one fails, the others still show, and the last good data stays on screen marked **old**. Container hosts are queried in parallel with an 8-second limit, so one dead host cannot stall the page.

## Bookmarks
![Bookmarks tab with sample data](docs/screenshots/bookmarks-dark.png)

Also: [light](docs/screenshots/bookmarks-light.png), [phone dark](docs/screenshots/bookmarks-phone-dark.png), [phone light](docs/screenshots/bookmarks-phone-light.png).

Links come from `bookmarks.json` next to `app.py`. Start from the example, then edit it:

```sh
cp bookmarks.example.json bookmarks.json
```

The file is read each time the tab opens, so reload the page after an edit; no restart is needed. Git ignores it. Without the file the tab says "No bookmarks yet". A mistake in it shows a message on that tab that says what to fix. Metrics keeps working either way.

| Field | Meaning |
|---|---|
| `hosts` | Optional. Names for addresses, for example `"media": "192.0.2.20"`. Write `{media}` in a `url` or `address` to use it, so moving a machine is a one-line edit. A name that is not listed is an error. |
| `groups[]` | `name` and `links`. Shown in file order. |
| `groups[].links[]` | `name` and `url`, plus optional `note` (what it is for) and `mark` (1 to 3 characters; made from the name if you leave it out). |
| `services[]` | Optional. `name`, `address` and optional `note`, for services without a web page. Shown as text, not links. |

Only full `http://` and `https://` addresses work, without a user name or password in them. Anyone who can open the dashboard can read the list, so do not put secrets in it.

Keys: `/` goes to search, `Enter` opens the first match, `Esc` clears.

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
| `PVE_VERIFY_SSL` | `true` (default) checks the certificate. Set `false` only for a self-signed certificate you cannot fix. |
| `PODMAN_HOSTS` | Comma-separated `name:user@address` pairs, for example `container-host-a:deploy@192.0.2.10` |

The container hosts must accept key-based SSH from the server (`BatchMode`, no password prompt).

## Permissions (least privilege)
Give the API token only what each panel needs.

| Panel | Proxmox permission | Without it |
|---|---|---|
| Host overview, VMs list, disks | `Sys.Audit` on the node (PVEAuditor role) | 403 names `Sys.Audit`; that panel shows an error |
| Storage space | `Datastore.Audit` on `/storage` | Storage lists only the pools it can audit. An empty list says so and names the permission. |
| VM start, reboot, shutdown | VM power permission (`VM.PowerMgmt` on the VM) | 403 names the permission |

Wear and health are shown only where Proxmox returns them. Wear is shown as Proxmox reports it; check its meaning on your hardware. Serial numbers are shown in the disk panel.

## Deploy
1. Copy `app.py`, `static/`, `requirements.txt`, the `.env` and, if you use it, your `bookmarks.json` to `/opt/homelab-dashboard/`. Upgrades do not touch `bookmarks.json`.
2. Create the venv there: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`.
3. Install the unit: `cp homelab-dashboard.service /etc/systemd/system/ && systemctl daemon-reload && systemctl enable --now homelab-dashboard`.
4. The service listens on `127.0.0.1:8000`, so other machines cannot reach it directly. Put a reverse proxy on the same machine in front of it. For example, in an nginx `server` block:

   ```nginx
   location / {
       proxy_pass http://127.0.0.1:8000;
   }
   ```

5. Check: `systemctl status homelab-dashboard`, `curl http://127.0.0.1:8000/` on the server, then open the proxy's address in a browser.

The proxy adds no sign-in unless you set one up, so the warning at the top still applies.

**Upgrading without a reverse proxy:** the unit used to listen on every network address (`0.0.0.0`). With the new unit, `http://<server>:8000/` stops answering from other machines. Set up a proxy first, or change `--host` in your copy of the unit if you accept the risk.

**Upgrading from an earlier version:** `PVE_VERIFY_SSL` now defaults to `true` (the old default was `false`). Before you restart, check your `.env`. If Proxmox uses a self-signed certificate and you have not fixed that, set `PVE_VERIFY_SSL=false` explicitly, or the dashboard will lose its Proxmox connection.

## Rollback
1. Keep the previous `app.py` and `static/` copied aside before deploying.
2. Put them back, then `systemctl restart homelab-dashboard`.
3. Or check out the previous commit on `main` and redeploy the same way.

## Limits and not yet done
- No sign-in, no HTTPS in the app. Put it behind a trusted network or a reverse proxy with authentication if you ever need it wider.
- Bookmarks are plain links: no up/down check, and no editing in the page.
- Temperature and SMART details are phase 2 (the panel shows a placeholder).
- Containers with auto-remove (`--rm`) disappear from the list when stopped. That is how Podman works.
- Not tested live: the real disk and storage lists, and real container host output. The tests use sample data and a fake SSH runner.

## Layout
- `app.py`: API (FastAPI). `static/index.html`: the whole page (no build step, no external scripts).
- `bookmarks.example.json`: sample bookmarks, also used for the screenshots.
- `tests/`: unit tests with a fake Proxmox and fake SSH, plus static page checks.
- `tools/browser_check.py`: opens the page in headless Chromium with `tools/sample_data.py` and checks it. Run with `python3 tools/browser_check.py`.
