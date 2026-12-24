# Physical machines (standalone Linux hosts over SSH)

The dashboard shows Linux machines that are not Proxmox guests (Raspberry Pi, NAS, a Fedora or Ubuntu box). It reads one JSON report per machine over SSH. Nothing is installed or changed by the dashboard itself. These steps are for the owner, run once per machine, with the owner's go-ahead.

## What the dashboard does
- Sends one command only: `lab-report` (the forced command below ignores anything else).
- Reads CPU, memory, root disk, temperature, uptime, failed services and pending updates.
- Shows a value it cannot get as "Not available", never as 0.
- Keeps the last good values and marks them old when a machine stops answering.

## Settings
Set `LINUX_MACHINES` in `.env` as comma-separated `name|user@address` entries, for example:

    LINUX_MACHINES=pi-01|labmon@192.0.2.21,nas|labmon@192.0.2.30

Use the dashboard's own address for `from=` below. Keys live on the machine, never in the dashboard UI.

## Per machine (owner steps)
1. Create the low-rights user:
       sudo useradd --system --create-home --shell /bin/sh labmon
2. Install the report script (root, mode 0755):
       sudo install -m 0755 tools/lab_report.py /usr/local/bin/lab-report
3. Install the package-list collector and its timer (runs hourly as `labmon`, reads lists, never refreshes them):
       sudo install -m 0755 tools/labmon_collect.py /usr/local/bin/labmon-collect
       sudo install -m 0644 tools/labmon-collect.service tools/labmon-collect.timer /etc/systemd/system/
       sudo systemctl daemon-reload && sudo systemctl enable --now labmon-collect.timer
4. Add the dashboard's public key with a forced command and a source limit, in `/home/labmon/.ssh/authorized_keys`:
       restrict,command="/usr/local/bin/lab-report",from="<dashboard IP>" ssh-ed25519 AAAA... dashboard
5. Check the host key at the machine's console the first time (the dashboard uses `BatchMode`, so an unknown host key fails rather than being accepted).

## Check it
- From the dashboard host: `ssh -o BatchMode=yes labmon@<address>` should print one JSON line and exit.
- A different command (for example `ssh ... ls`) should still print the report, because the forced command ignores it.

## Not covered yet
- The collector script ran on Ubuntu and Fedora (and Debian in a container); the Ubuntu and Fedora runs are done in review.
- The systemd unit has not been run on Fedora; only `systemd-analyze verify` has checked it.
- Raspberry Pi OS reboot detection shows "not known" unless the marker file `/run/reboot-required` is present.

## Physical machines and the hourly checks (#181, #217)

The Infrastructure tab has no separate "Hourly checks" section. The hourly copy job's verdicts go onto the cards they belong to. An hourly copy job puts two files in one folder (`HOST_REPORT_DIR`, default `/var/lib/homelab-dashboard/monitor-copy`): `last-status.json` (one list of entries per host) and `report/index.html` (the full report).

- **One badge per card.** Each VM Host, Virtual machine and Physical machine card shows the worse of its live state and its hourly verdict (Good, Needs attention, Failing). The reasons from the hourly copy are listed under the badge.
- **How rows are matched.** A row goes to the first card whose name matches it, ignoring case. A VM is matched by its name. A Linux machine is matched by its name too. If a Linux machine runs as a VM with another name, set it in Settings, `LINUX_VM_LINKS` (`machine=VM name`). A Linux machine that is a VM is shown inside that VM's card. The Proxmox node is matched by its node name.
- **Other machines.** A row that matches no card is listed in one line, "Other machines", under Physical machines.
- **Inside the VM.** A Linux machine that is a VM shows its readings in an "Inside the VM (Linux readings)" block, closed by default. It stays open across refreshes. Its warnings still show on the VM card's badge and reasons while the block is closed.
- **Physical machine cards** look like VM cards. Click one for the last 24 hours of CPU and memory, with labelled axes.
- **Old copy.** Older than two hours, the copy is marked as old on VM Hosts, Virtual machines and Physical machines, and each verdict reads "(old)". An old verdict is never shown as current.
- A missing or badly formed copy is shown as "Not available" with the reason, never as healthy hosts.
- The full report is under Physical machines, in a frame with no scripts, no network and no storage (`sandbox` plus a restrictive Content-Security-Policy).
- The dashboard only reads these files. It never writes, moves or deletes them, and the routes need sign-in: `GET /api/host-report` and `GET /api/host-report/page`.

Run the checks with `python3 -m pytest tests/test_host_report.py` and `python3 tools/browser_check.py hosthealth linux linux-trends` (sample data only).
