"""Sample API replies for the browser checks and README screenshots. Placeholder names and 192.0.2.x addresses only."""

HOST = {"node": "pve-node", "cpu": 2.5, "mem_used": 20.8, "mem_total": 30.8, "disk_used": 23.5, "disk_total": 93.9, "uptime": 185000}

VMS = [
    {"vmid": 101, "name": "vm_example_a", "status": "stopped", "cpu": 0, "mem": 0, "maxmem": 8, "uptime": 0},
    {"vmid": 110, "name": "vm_example_b", "status": "running", "cpu": 1.4, "mem": 4.74, "maxmem": 8, "uptime": 4000},
    {"vmid": 111, "name": "vm_example_c", "status": "running", "cpu": 1.5, "mem": 8.0, "maxmem": 8, "uptime": 180000},
    {"vmid": 112, "name": "vm_example_d", "status": "running", "cpu": 3.6, "mem": 1.9, "maxmem": 2, "uptime": 170000},
]

DISKS = [
    {"device": "/dev/sda", "model": "EXAMPLE SSD 1000", "type": "ssd", "size_gb": 931.5, "used": "LVM", "health": "PASSED", "wear": 97, "serial": "EX-0001"},
    {"device": "/dev/sdb", "model": "EXAMPLE HDD 4000", "type": "hdd", "size_gb": 3725.3, "used": "ext4", "health": "PASSED", "wear": None, "serial": None},
    {"device": "/dev/sdc", "model": None, "type": "usb", "size_gb": None, "used": None, "health": None, "wear": None, "serial": None},
]

STORAGE = {"items": [
    {"storage": "local", "type": "dir", "content": "iso,vztmpl", "active": True, "total_gb": 93.9, "used_gb": 23.5, "used_pct": 25.0},
    {"storage": "backup-store", "type": "pbs", "content": "backup", "active": True, "total_gb": 4000, "used_gb": 1200, "used_pct": 30.0},
], "message": None}

HOSTS = {"hosts": [
    {"host": "container-host-a", "host_ip": "192.0.2.10", "ok": True, "error": None, "containers": [
        {"host": "container-host-a", "host_ip": "192.0.2.10", "id": "abcdef123456", "name": "app_example_d", "image": "docker.io/app_example_d/app_example_d", "status": "running", "ports": [{"host_port": 11434, "container_port": 11434, "protocol": "tcp"}], "cpu": 3.2, "mem_pct": 0.1, "mem_usage": "9MB / 8GB"},
        {"host": "container-host-a", "host_ip": "192.0.2.10", "id": "1111222233334444", "name": "app_example_c", "image": "localhost/app_example_c", "status": "running", "ports": [{"host_port": 8081, "container_port": 8081, "protocol": "tcp"}], "cpu": 3.5, "mem_pct": 1.2, "mem_usage": "93MB / 8GB"},
    ]},
    {"host": "container-host-b", "host_ip": "192.0.2.11", "ok": True, "error": None, "containers": [
        {"host": "container-host-b", "host_ip": "192.0.2.11", "id": "9999888877776666", "name": "app_example_a", "image": "ghcr.io/example/app_example_a", "status": "running", "ports": [], "cpu": 0.7, "mem_pct": 4.0, "mem_usage": "1.3GB / 8GB"},
        {"host": "container-host-b", "host_ip": "192.0.2.11", "id": "5555444433332222", "name": "app_example_b", "image": "ghcr.io/example/music", "status": "exited", "ports": [], "cpu": 0, "mem_pct": 0, "mem_usage": "0B / 8GB"},
    ]},
], "generated_at": "2026-12-20T09:30:00+00:00"}

LOGS = "2026-12-20T09:29:01Z starting\n2026-12-20T09:29:02Z listening on 0.0.0.0:11434\n2026-12-20T09:29:40Z model loaded\n"
