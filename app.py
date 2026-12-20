"""Homelab dashboard API.

Reads a Proxmox VE node (host status, VMs, disks, storage) and runs Podman
commands on remote hosts over SSH. The only write actions are VM power
actions and container start/stop/restart. There is no sign-in: anyone who
can reach the port can use them, so run this on a trusted network only.
It also serves the links in bookmarks.json, read-only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Optional
from urllib.parse import quote, urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.staticfiles import StaticFiles

log = logging.getLogger("homelab-dashboard")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
SYSTEM_ENV_FILE = Path("/opt/homelab-dashboard/.env")
BOOKMARKS_FILE = BASE_DIR / "bookmarks.json"

CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
HOST_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SSH_TARGET_RE = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9.-]+$")
NODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

HOST_QUERY_TIMEOUT = 8.0  # seconds, per container host, for the whole query
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
GIB = 1024**3

HINT_SYS_AUDIT = "The token needs Sys.Audit on the node (for example the PVEAuditor role on /nodes/<node>)."
HINT_DATASTORE = (
    "The token needs Datastore.Audit on /storage. Only storage it can audit is listed. See the README."
)
HINT_VM = "The token needs VM power permissions (for example VM.PowerMgmt on the VM)."


@dataclass
class Settings:
    pve_host: str = ""
    pve_node: str = "pve"
    pve_token_id: str = ""
    pve_token_secret: str = ""
    pve_verify_ssl: bool = True
    podman_hosts: dict[str, str] = field(default_factory=dict)

    @property
    def pve_configured(self) -> bool:
        return bool(self.pve_host and self.pve_token_id and self.pve_token_secret)


class SshError(Exception):
    def __init__(self, message: str, timed_out: bool = False):
        super().__init__(message)
        self.timed_out = timed_out


def _find_env_file(env: dict[str, str]) -> Optional[Path]:
    for candidate in (env.get("HOMELAB_ENV_FILE"), BASE_DIR / ".env", SYSTEM_ENV_FILE):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    return None


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def parse_podman_hosts(raw: str) -> dict[str, str]:
    hosts: dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" not in item:
            log.warning("Skipping PODMAN_HOSTS entry without a name")
            continue
        name, target = (part.strip() for part in item.split(":", 1))
        if not HOST_NAME_RE.match(name) or not SSH_TARGET_RE.match(target):
            log.warning("Skipping invalid PODMAN_HOSTS entry named %r", name)
            continue
        hosts[name] = target
    return hosts


def load_settings(environ: Optional[dict[str, str]] = None) -> Settings:
    """Read settings from the environment. Pass a dict (tests) to skip the .env file."""
    if environ is None:
        env = dict(os.environ)
        env_file = _find_env_file(env)
        if env_file:
            for key, value in _read_env_file(env_file).items():
                env.setdefault(key, value)
    else:
        env = dict(environ)
    node = env.get("PVE_NODE", "pve").strip() or "pve"
    return Settings(
        pve_host=env.get("PVE_HOST", "").strip().rstrip("/"),
        pve_node=node,
        pve_token_id=env.get("PVE_TOKEN_ID", "").strip(),
        pve_token_secret=env.get("PVE_TOKEN_SECRET", "").strip(),
        pve_verify_ssl=env.get("PVE_VERIFY_SSL", "true").strip().lower() in ("1", "true", "yes", "on"),
        podman_hosts=parse_podman_hosts(env.get("PODMAN_HOSTS", "")),
    )


def validate_container_name(container_name: str) -> None:
    # The first character must be a letter or digit, so podman never reads the name as an option.
    if not CONTAINER_NAME_RE.match(container_name):
        raise HTTPException(status_code=400, detail="Invalid container name")


def parse_pct(val: Any) -> float:
    if val is None:
        return 0.0
    try:
        return round(float(str(val).strip().rstrip("%")), 1)
    except ValueError:
        return 0.0


def _int_or_none(val: Any) -> Optional[int]:
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _first_line(text: Optional[str]) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:200]
    return ""


def _run_ssh(target: str, command: str, timeout: float, merge_stderr: bool = False) -> str:
    """Run one command on a remote host. Errors are reduced to one short line."""
    kwargs: dict[str, Any] = {"text": True, "timeout": timeout}
    kwargs["stderr"] = subprocess.STDOUT if merge_stderr else subprocess.PIPE
    try:
        return subprocess.check_output(["ssh", *SSH_OPTS, target, command], **kwargs)
    except subprocess.TimeoutExpired:
        raise SshError(f"no answer within {int(timeout)} s", timed_out=True)
    except subprocess.CalledProcessError as exc:
        detail = _first_line(exc.output if merge_stderr else exc.stderr)
        raise SshError(detail or f"exit code {exc.returncode}")
    except OSError:
        raise SshError("the ssh client is not available on this server")


def normalize_disk(d: dict[str, Any]) -> dict[str, Any]:
    size = d.get("size")
    wear = d.get("wearout")
    return {
        "device": d.get("devpath") or None,
        "model": d.get("model") or None,
        "type": d.get("type") or None,
        "size_gb": round(size / GIB, 1) if isinstance(size, (int, float)) and size > 0 else None,
        "used": d.get("used") or None,
        "health": d.get("health") or None,
        "wear": wear if isinstance(wear, (int, float)) and not isinstance(wear, bool) else None,
        "serial": d.get("serial") or None,
    }


def normalize_storage(s: dict[str, Any]) -> Optional[dict[str, Any]]:
    total = s.get("total")
    used = s.get("used")
    if not s.get("storage"):
        return None
    has_total = isinstance(total, (int, float)) and total > 0
    return {
        "storage": str(s["storage"]),
        "type": s.get("type") or None,
        "content": s.get("content") or None,
        "active": bool(s.get("active")),
        "total_gb": round(total / GIB, 1) if has_total else None,
        "used_gb": round(used / GIB, 1) if isinstance(used, (int, float)) and has_total else None,
        "used_pct": round(used / total * 100, 1) if isinstance(used, (int, float)) and has_total else None,
    }


def normalize_ports(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    ports = []
    for p in raw:
        if not isinstance(p, dict):
            continue
        host_port = _int_or_none(p.get("host_port"))
        if host_port is None:
            continue
        protocol = str(p.get("protocol") or "tcp").lower()
        ports.append(
            {
                "host_port": host_port,
                "container_port": _int_or_none(p.get("container_port")),
                "protocol": protocol if protocol in ("tcp", "udp") else "tcp",
            }
        )
    return ports


def parse_podman_output(out: str, host_ip: str) -> list[dict[str, Any]]:
    ps_raw, _, stats_raw = out.partition("---STATS---")
    items = json.loads(ps_raw.strip() or "[]")
    stats_items = json.loads(stats_raw.strip() or "[]")
    stats_map: dict[str, dict[str, Any]] = {}
    for s in stats_items:
        cid = str(s.get("id") or s.get("ID") or "")[:12]
        cname = s.get("name") or s.get("Name") or ""
        if cid:
            stats_map[cid] = s
        if cname:
            stats_map[cname] = s
    containers = []
    for c in items:
        names = c.get("Names") or []
        cid = str(c.get("Id") or c.get("ID") or "")[:12]
        cname = names[0] if names else cid
        st = stats_map.get(cid) or stats_map.get(cname) or {}
        containers.append(
            {
                "host_ip": host_ip,
                "id": cid,
                "name": cname,
                "image": c.get("Image") or "",
                "status": c.get("State") or c.get("Status") or "unknown",
                "ports": normalize_ports(c.get("Ports")),
                "cpu": parse_pct(st.get("cpu_percent") or st.get("CPUPerc") or st.get("CPU")),
                "mem_pct": parse_pct(st.get("mem_percent") or st.get("MemPerc")),
                "mem_usage": st.get("mem_usage") or st.get("MemUsage") or "",
            }
        )
    return containers


PODMAN_LIST_CMD = (
    "podman ps -a --format json; "
    "echo '---STATS---'; "
    "podman stats --no-stream --format json 2>/dev/null || echo '[]'"
)


def query_container_host(name: str, target: str, run_ssh: Callable[..., str]) -> dict[str, Any]:
    host_ip = target.split("@", 1)[1] if "@" in target else target
    result: dict[str, Any] = {"host": name, "host_ip": host_ip, "ok": False, "error": None, "containers": []}
    try:
        out = run_ssh(target, PODMAN_LIST_CMD, HOST_QUERY_TIMEOUT)
        result["containers"] = [dict(c, host=name) for c in parse_podman_output(out, host_ip)]
        result["ok"] = True
    except SshError as exc:
        result["error"] = str(exc)
    except ValueError:
        result["error"] = "unexpected output from podman"
    except Exception:  # never let one host break the page
        log.exception("Unexpected error while querying container host %s", name)
        result["error"] = "unexpected error (see the server log)"
    return result


class BookmarksError(Exception):
    """bookmarks.json has a mistake. The message is shown on the page after the file name."""


def _mistake(where: str, problem: str) -> BookmarksError:
    return BookmarksError(f"has a mistake in {where}: {problem}")


def _text(item: dict[str, Any], key: str, where: str, required: bool = True) -> str:
    value = item.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise _mistake(where, f'"{key}" must be text')
    return value.strip()


def _objects(parent: dict[str, Any], key: str, where: str, required: bool = True) -> list[dict[str, Any]]:
    value = parent.get(key)
    if value is None and not required:
        return []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise _mistake(where, f'"{key}" must be a list of {{ }} items')
    return value


def _fill_hosts(text: str, hosts: dict[str, str], where: str) -> str:
    def lookup(match: re.Match[str]) -> str:
        if match[1] not in hosts:
            raise _mistake(where, f'"{match[1][:60]}" is not listed under "hosts"')
        return hosts[match[1]]

    return re.sub(r"\{([^{}]*)\}", lookup, text)


def _check_link_url(url: str, where: str) -> None:
    try:
        parts = urlsplit(url)
        valid = bool(parts.hostname) and (parts.port is None or parts.port > 0)
    except ValueError:
        valid = False
    # Browsers read a backslash as a slash and drop tabs, so neither may hide where a link goes.
    if not valid or parts.scheme not in ("http", "https") or re.search(r"[\s\\{}\x00-\x1f\x7f]", url):
        raise _mistake(where, "the address must be a full http:// or https:// address")
    if "@" in parts.netloc:
        raise _mistake(where, "the address must not contain a user name or password")


def _default_mark(name: str) -> str:
    words = re.findall(r"\w+", name)
    if len(words) > 1:
        return (words[0][0] + words[1][0]).upper()
    word = words[0] if words else name
    return word[0].upper() + word[1:2]


def load_bookmarks(path: Path) -> dict[str, Any]:
    """Read and check the bookmarks file. No file means no bookmarks; a mistake raises BookmarksError."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {"groups": [], "services": []}
    except OSError:
        raise BookmarksError("cannot be read by the server (check its permissions)")
    except json.JSONDecodeError as exc:
        raise BookmarksError(f"is not valid JSON (line {exc.lineno})")
    except (ValueError, RecursionError):
        raise BookmarksError("is not valid JSON")
    if not isinstance(data, dict):
        raise BookmarksError('must be one { } object with a "groups" list')

    hosts = data.get("hosts") or {}
    if not isinstance(hosts, dict) or not all(isinstance(v, str) and v.strip() for v in hosts.values()):
        raise _mistake('"hosts"', "it must be a { } object of names and addresses")
    hosts = {name: address.strip() for name, address in hosts.items()}

    groups = []
    for number, raw_group in enumerate(_objects(data, "groups", "the top level"), 1):
        group_name = _text(raw_group, "name", f"group {number}")
        links = []
        for position, raw in enumerate(_objects(raw_group, "links", f'group "{group_name[:60]}"'), 1):
            name = _text(raw, "name", f'group "{group_name[:60]}", link {position}')
            where = f'link "{name[:60]}"'
            url = _fill_hosts(_text(raw, "url", where), hosts, where)
            _check_link_url(url, where)
            mark = _text(raw, "mark", where, required=False) or _default_mark(name)
            if len(mark) > 3:
                raise _mistake(where, '"mark" can have at most 3 characters')
            links.append({"name": name, "note": _text(raw, "note", where, required=False), "url": url, "mark": mark})
        groups.append({"name": group_name, "links": links})

    services = []
    for number, raw in enumerate(_objects(data, "services", "the top level", required=False), 1):
        name = _text(raw, "name", f"service {number}")
        where = f'service "{name[:60]}"'
        services.append(
            {
                "name": name,
                "note": _text(raw, "note", where, required=False),
                "address": _fill_hosts(_text(raw, "address", where), hosts, where),
            }
        )
    return {"groups": groups, "services": services}


def create_app(
    settings: Optional[Settings] = None,
    *,
    ssh_runner: Optional[Callable[..., str]] = None,
    pve_transport: Optional[httpx.BaseTransport] = None,
    bookmarks_file: Path = BOOKMARKS_FILE,
) -> FastAPI:
    settings = settings or load_settings()
    run_ssh = ssh_runner or _run_ssh
    app = FastAPI(title="Homelab Control API", version="2.0.0")

    def pve_call(method: str, path: str, hint: str) -> Any:
        if not settings.pve_configured:
            raise HTTPException(status_code=503, detail="Proxmox is not configured (see .env.example)")
        headers = {"Authorization": f"PVEAPIToken={settings.pve_token_id}={settings.pve_token_secret}"}
        node_path = quote(settings.pve_node, safe="")
        try:
            with httpx.Client(
                base_url=settings.pve_host,
                headers=headers,
                verify=settings.pve_verify_ssl,
                timeout=10.0,
                transport=pve_transport,
            ) as client:
                r = client.request(method, f"/api2/json{path.replace('{node}', node_path)}")
        except httpx.TimeoutException:
            raise HTTPException(status_code=504, detail="Proxmox did not answer in time")
        except httpx.HTTPError:
            log.warning("Proxmox request failed (%s %s)", method, path)
            raise HTTPException(status_code=502, detail="Proxmox is unreachable")
        if r.status_code in (401, 403):
            raise HTTPException(status_code=403, detail=f"Proxmox refused access (HTTP {r.status_code}). {hint}")
        if r.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"Proxmox returned HTTP {r.status_code}")
        try:
            return r.json().get("data")
        except ValueError:
            raise HTTPException(status_code=502, detail="Proxmox returned an unexpected reply")

    def target_for(host_name: str) -> str:
        target = settings.podman_hosts.get(host_name)
        if not target:
            raise HTTPException(status_code=404, detail=f"Unknown host: {host_name}")
        return target

    @app.get("/api/host")
    def get_host_status():
        d = pve_call("GET", "/nodes/{node}/status", HINT_SYS_AUDIT) or {}
        rootfs = d.get("rootfs", {}) or {}
        mem = d.get("memory", {}) or {}
        return {
            "node": settings.pve_node,
            "cpu": round((d.get("cpu") or 0) * 100, 1),
            "mem_used": round((mem.get("used") or 0) / GIB, 2),
            "mem_total": round((mem.get("total") or 1) / GIB, 2),
            "disk_used": round((rootfs.get("used") or 0) / GIB, 2),
            "disk_total": round((rootfs.get("total") or 1) / GIB, 2),
            "uptime": d.get("uptime") or 0,
        }

    @app.get("/api/vms")
    def list_vms():
        data = pve_call("GET", "/nodes/{node}/qemu", HINT_SYS_AUDIT) or []
        return [
            {
                "vmid": vm["vmid"],
                "name": vm.get("name") or f"vm-{vm['vmid']}",
                "status": vm.get("status") or "unknown",
                "cpu": round((vm.get("cpu") or 0) * 100, 1),
                "mem": round((vm.get("mem") or 0) / GIB, 2),
                "maxmem": round((vm.get("maxmem") or 1) / GIB, 2),
                "uptime": vm.get("uptime") or 0,
            }
            for vm in sorted(data, key=lambda x: x["vmid"])
        ]

    @app.get("/api/disks")
    def list_disks():
        """Read-only. Lists every disk Proxmox returns; nothing is hard-coded."""
        data = pve_call("GET", "/nodes/{node}/disks/list", HINT_SYS_AUDIT) or []
        return {"items": [normalize_disk(d) for d in data if isinstance(d, dict)]}

    @app.get("/api/storage")
    def list_storage():
        """Read-only. Proxmox lists only the storage this token can audit."""
        data = pve_call("GET", "/nodes/{node}/storage", HINT_DATASTORE) or []
        items = [n for n in (normalize_storage(s) for s in data if isinstance(s, dict)) if n]
        message = None
        if not items:
            message = (
                "No storage is visible to this token. The token needs Datastore.Audit on /storage, "
                "and only storage it can audit is listed."
            )
        return {"items": items, "message": message}

    @app.post("/api/vms/{vmid}/{action}")
    def control_vm(vmid: int, action: Literal["start", "stop", "shutdown", "reboot"]):
        data = pve_call("POST", f"/nodes/{{node}}/qemu/{vmid}/status/{action}", HINT_VM)
        return {"ok": True, "vmid": vmid, "action": action, "task": data}

    @app.get("/api/containers")
    def list_containers():
        """Queries every container host in parallel. A slow or dead host reports its own error."""
        hosts = settings.podman_hosts
        if not hosts:
            return {"hosts": [], "generated_at": _now()}
        executor = ThreadPoolExecutor(max_workers=min(8, len(hosts)))
        futures = {
            name: executor.submit(query_container_host, name, target, run_ssh) for name, target in hosts.items()
        }
        done, _ = wait(list(futures.values()), timeout=HOST_QUERY_TIMEOUT + 1.0)
        executor.shutdown(wait=False, cancel_futures=True)
        results = []
        for name, target in hosts.items():
            future = futures[name]
            if future in done and not future.cancelled():
                results.append(future.result())
            else:
                host_ip = target.split("@", 1)[1] if "@" in target else target
                results.append(
                    {"host": name, "host_ip": host_ip, "ok": False, "error": "no answer in time", "containers": []}
                )
        return {"hosts": results, "generated_at": _now()}

    @app.post("/api/containers/{host_name}/{container_name}/{action}")
    def control_container(host_name: str, container_name: str, action: Literal["start", "stop", "restart"]):
        target = target_for(host_name)
        validate_container_name(container_name)
        try:
            run_ssh(target, f"podman {action} {container_name}", 20, merge_stderr=True)
        except SshError as exc:
            raise HTTPException(status_code=504 if exc.timed_out else 500, detail=str(exc))
        return {"ok": True, "host": host_name, "container": container_name, "action": action}

    @app.get("/api/containers/{host_name}/{container_name}/logs")
    def get_container_logs(
        host_name: str,
        container_name: str,
        tail: int = Query(default=150, ge=10, le=1000),
    ):
        target = target_for(host_name)
        validate_container_name(container_name)
        try:
            out = run_ssh(target, f"podman logs --tail {tail} --timestamps {container_name}", 15, merge_stderr=True)
        except SshError as exc:
            raise HTTPException(status_code=504 if exc.timed_out else 502, detail=str(exc))
        return {"host": host_name, "container": container_name, "tail": tail, "logs": out}

    @app.get("/api/bookmarks")
    def get_bookmarks():
        """Read-only. The file is read on every request, so an edit needs no restart."""
        try:
            return load_bookmarks(bookmarks_file)
        except BookmarksError as exc:
            detail = f"bookmarks.json {exc}. Fix the file and reload. The Metrics tab is not affected."
            raise HTTPException(status_code=500, detail=detail)

    if STATIC_DIR.is_dir():
        app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
    return app


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


app = create_app()
