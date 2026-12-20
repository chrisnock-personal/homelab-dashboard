import json
import os
import subprocess
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="Homelab Control API")

env_file = Path("/opt/homelab-dashboard/.env")
if env_file.exists():
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

PVE_HOST = os.environ["PVE_HOST"].rstrip("/")
PVE_NODE = os.environ.get("PVE_NODE", "pve")
PVE_TOKEN = f"PVEAPIToken={os.environ['PVE_TOKEN_ID']}={os.environ['PVE_TOKEN_SECRET']}"
PVE_VERIFY_SSL = os.environ.get("PVE_VERIFY_SSL", "false").lower() == "true"

PODMAN_HOSTS = {}
for item in os.environ.get("PODMAN_HOSTS", "").split(","):
    item = item.strip()
    if ":" in item:
        name, target = item.split(":", 1)
        PODMAN_HOSTS[name.strip()] = target.strip()


def pve_headers():
    return {"Authorization": PVE_TOKEN}


def validate_container_name(container_name: str):
    if not all(ch.isalnum() or ch in "-_." for ch in container_name):
        raise HTTPException(status_code=400, detail="Invalid container name")


def parse_pct(val) -> float:
    if val is None:
        return 0.0
    s = str(val).strip().rstrip("%")
    try:
        return round(float(s), 1)
    except ValueError:
        return 0.0


@app.get("/api/host")
async def get_host_status():
    async with httpx.AsyncClient(verify=PVE_VERIFY_SSL, timeout=10) as client:
        r = await client.get(
            f"{PVE_HOST}/api2/json/nodes/{PVE_NODE}/status",
            headers=pve_headers(),
        )
        r.raise_for_status()
        d = r.json().get("data", {})
        rootfs = d.get("rootfs", {})
        mem = d.get("memory", {})
    return {
        "node": PVE_NODE,
        "cpu": round(d.get("cpu", 0) * 100, 1),
        "mem_used": round(mem.get("used", 0) / (1024**3), 2),
        "mem_total": round(mem.get("total", 1) / (1024**3), 2),
        "disk_used": round(rootfs.get("used", 0) / (1024**3), 2),
        "disk_total": round(rootfs.get("total", 1) / (1024**3), 2),
        "uptime": d.get("uptime", 0),
    }


@app.get("/api/vms")
async def list_vms():
    async with httpx.AsyncClient(verify=PVE_VERIFY_SSL, timeout=10) as client:
        r = await client.get(f"{PVE_HOST}/api2/json/nodes/{PVE_NODE}/qemu", headers=pve_headers())
        r.raise_for_status()
        data = r.json().get("data", [])
    return [
        {
            "vmid": vm["vmid"],
            "name": vm.get("name", f"vm-{vm['vmid']}"),
            "status": vm.get("status", "unknown"),
            "cpu": round(vm.get("cpu", 0) * 100, 1),
            "mem": round(vm.get("mem", 0) / (1024**3), 2),
            "maxmem": round(vm.get("maxmem", 1) / (1024**3), 2),
            "uptime": vm.get("uptime", 0),
        }
        for vm in sorted(data, key=lambda x: x["vmid"])
    ]


@app.post("/api/vms/{vmid}/{action}")
async def control_vm(vmid: int, action: Literal["start", "stop", "shutdown", "reboot"]):
    async with httpx.AsyncClient(verify=PVE_VERIFY_SSL, timeout=15) as client:
        r = await client.post(
            f"{PVE_HOST}/api2/json/nodes/{PVE_NODE}/qemu/{vmid}/status/{action}",
            headers=pve_headers(),
        )
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=r.text)
    return {"ok": True, "vmid": vmid, "action": action, "task": r.json().get("data")}


@app.get("/api/containers")
def list_containers():
    results = []
    for host_name, ssh_target in PODMAN_HOSTS.items():
        host_ip = ssh_target.split("@", 1)[1] if "@" in ssh_target else ssh_target
        remote_cmd = (
            "podman ps -a --format json; "
            "echo '---STATS---'; "
            "podman stats --no-stream --format json 2>/dev/null || echo '[]'"
        )
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", ssh_target, remote_cmd]
        try:
            out = subprocess.check_output(cmd, text=True, timeout=15)
            parts = out.split("---STATS---", 1)
            ps_raw = parts[0].strip()
            stats_raw = parts[1].strip() if len(parts) > 1 else "[]"
            items = json.loads(ps_raw) if ps_raw else []
            stats_items = json.loads(stats_raw) if stats_raw else []
            stats_map = {}
            for s in stats_items:
                cid = (s.get("id") or s.get("ID") or "")[:12]
                cname = s.get("name") or s.get("Name") or ""
                if cid:
                    stats_map[cid] = s
                if cname:
                    stats_map[cname] = s
            for c in items:
                names = c.get("Names", [])
                cid = c.get("Id", "")[:12]
                cname = names[0] if names else cid
                st = stats_map.get(cid) or stats_map.get(cname) or {}
                results.append(
                    {
                        "host": host_name,
                        "host_ip": host_ip,
                        "id": cid,
                        "name": cname,
                        "image": c.get("Image", ""),
                        "status": c.get("State", "unknown"),
                        "ports": c.get("Ports", []),
                        "cpu": parse_pct(st.get("cpu_percent") or st.get("CPUPerc")),
                        "mem_pct": parse_pct(st.get("mem_percent") or st.get("MemPerc")),
                        "mem_usage": st.get("mem_usage") or st.get("MemUsage") or "",
                    }
                )
        except Exception as exc:
            results.append(
                {
                    "host": host_name,
                    "host_ip": host_ip,
                    "name": "connection-error",
                    "status": "error",
                    "error": str(exc),
                }
            )
    return results


@app.post("/api/containers/{host_name}/{container_name}/{action}")
def control_container(host_name: str, container_name: str, action: Literal["start", "stop", "restart"]):
    ssh_target = PODMAN_HOSTS.get(host_name)
    if not ssh_target:
        raise HTTPException(status_code=404, detail=f"Unknown host: {host_name}")
    validate_container_name(container_name)
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", ssh_target, f"podman {action} {container_name}"]
    try:
        subprocess.check_output(cmd, text=True, timeout=20, stderr=subprocess.STDOUT)
    except subprocess.CalledProcessError as exc:
        raise HTTPException(status_code=500, detail=exc.output)
    return {"ok": True, "host": host_name, "container": container_name, "action": action}


@app.get("/api/containers/{host_name}/{container_name}/logs")
def get_container_logs(
    host_name: str,
    container_name: str,
    tail: int = Query(default=150, ge=10, le=1000),
):
    ssh_target = PODMAN_HOSTS.get(host_name)
    if not ssh_target:
        raise HTTPException(status_code=404, detail=f"Unknown host: {host_name}")
    validate_container_name(container_name)
    cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        ssh_target,
        f"podman logs --tail {tail} --timestamps {container_name}",
    ]
    try:
        out = subprocess.check_output(cmd, text=True, timeout=15, stderr=subprocess.STDOUT)
    except subprocess.CalledProcessError as exc:
        raise HTTPException(status_code=500, detail=exc.output)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Timed out fetching logs over SSH")
    return {"host": host_name, "container": container_name, "tail": tail, "logs": out}


app.mount("/", StaticFiles(directory="/opt/homelab-dashboard/static", html=True), name="static")