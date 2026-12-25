"""Container image update check (#26, second slice). Read-only: nothing is pulled, started or changed.

About once a day per container host, over the SSH the page already uses:
1. The host lists each container with the image it runs and that image's registry digest, as it was pulled.
2. The host asks the image's registry for the current digest of the same tag with a HEAD request.
   Only headers are fetched, so no image is downloaded.
Images pinned to a version (for example postgres:16.2, or a digest) and images built locally are not asked about.
A container that cannot be checked says why; it is never shown as up to date without a registry answer.
"""

from __future__ import annotations

import base64
import json
import re
import shlex
import threading
import time
from typing import Any, Callable

CHECK_SECONDS = 24 * 3600.0  # a host is checked about once a day
RETRY_AFTER_FAILURE_S = 3600.0  # a host that could not be read is tried again after an hour
MAX_CONTAINERS = 60  # per host; more are listed but not checked
PER_REQUEST_TIMEOUT = 10  # seconds per registry request on the host
RunSsh = Callable[..., str]  # (target, command, timeout) -> stdout

# The list step: one line per container, "name|image|RepoDigests as JSON" (or "null" when the image is local only).
LIST_CMD = (
    "podman ps -a --format '{{.Names}}|{{.Image}}' | while IFS='|' read -r name ref; do "
    "digests=$(podman image inspect --format '{{json .RepoDigests}}' \"$ref\" 2>/dev/null) || digests=null; "
    "printf '%s|%s|%s\\n' \"$name\" \"$ref\" \"$digests\"; done"
)

# The registry step, run on the host as a POSIX shell script. Each line: "label<TAB>http code<TAB>digest".
# Docker Hub, ghcr.io and lscr.io need an anonymous pull token first (lscr.io images are served with ghcr.io's
# token); other registries answer HEAD directly or refuse (401/403).
REGISTRY_SCRIPT = r"""
check() {
  label=$1; reg=$2; repo=$3; tag=$4; auth=''
  tok=''
  if [ "$reg" = registry-1.docker.io ]; then
    tok=$(curl -s --max-time %(t)d "https://auth.docker.io/token?service=registry.docker.io&scope=repository:$repo:pull" | sed -n 's/.*"token":"\([^"]*\)".*/\1/p')
  elif [ "$reg" = ghcr.io ] || [ "$reg" = lscr.io ]; then
    tok=$(curl -s --max-time %(t)d "https://ghcr.io/token?scope=repository:$repo:pull" | sed -n 's/.*"token":"\([^"]*\)".*/\1/p')
  fi
  [ -n "$tok" ] && auth="Authorization: Bearer $tok"
  resp=$(curl -s -I --max-time %(t)d -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json' ${auth:+-H "$auth"} -w '\nCODE %%{http_code}\n' "https://$reg/v2/$repo/manifests/$tag")
  code=$(printf '%%s\n' "$resp" | sed -n 's/^CODE //p')
  dig=$(printf '%%s\n' "$resp" | tr -d '\r' | sed -n 's/^[Dd]ocker-[Cc]ontent-[Dd]igest: //p' | head -1)
  printf '%%s\t%%s\t%%s\n' "$label" "${code:-000}" "$dig"
}
%(calls)s
"""

PUBLIC = {"ok", "error", "rows", "checked_at"}  # fields a host shows; the SSH target stays out of the answer
PINNED_TAG = re.compile(r"^v?\d+(?:\.\d+)+(?:[-_.][A-Za-z0-9._-]+)?$")  # 16.2, 1.2.3, v2.0-alpine
STATE_WORDS = {
    "current": "Up to date",
    "newer": "Newer image available",
    "pinned": "Pinned",
    "local": "Can't check: built locally",
    "private": "Can't check: the registry needs a sign-in",
    "rate": "Can't check: registry rate limit reached",
    "offline": "Can't check: the registry did not answer",
    "missing": "Can't check: tag not found in the registry",
    "unknown": "Can't check: no usable answer from the registry",
    "skipped": "Not checked: too many containers on this host",
}


class ImageRef:
    """An image name split into registry, repository and tag (or digest)."""

    def __init__(self, ref: str):
        self.ref = ref
        self.digest_pinned = "@" in ref
        name = ref.split("@", 1)[0]
        tag = "latest"
        last = name.rsplit("/", 1)[-1]
        if ":" in last:
            name, tag = name.rsplit(":", 1)
        self.tag = tag
        parts = name.split("/")
        if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
            registry, repo = parts[0], "/".join(parts[1:])
        else:
            registry, repo = "docker.io", name if "/" in name else f"library/{name}"
        if registry in ("docker.io", "index.docker.io"):
            registry = "registry-1.docker.io"
        self.registry = registry
        self.repo = repo

    @property
    def pinned(self) -> bool:
        return self.digest_pinned or bool(PINNED_TAG.match(self.tag))

    @property
    def local(self) -> bool:
        """Built on this host (a localhost registry): there is no registry to ask."""
        return self.registry == "localhost" or self.registry.startswith("localhost:")


def local_digests(repo_digests: Any) -> set[str]:
    """The digests ("sha256:...") of an image's RepoDigests list (None or not a list gives none)."""
    if not isinstance(repo_digests, list):
        return set()
    return {d.split("@", 1)[1] for d in repo_digests if isinstance(d, str) and "@" in d}


def parse_list(out: str) -> list[dict[str, Any]]:
    """Each line: name|image|digests JSON. Raises ValueError when a line is not in that shape."""
    rows: list[dict[str, Any]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        name, sep, rest = line.partition("|")
        image, sep2, digests = rest.partition("|")
        if not sep or not sep2 or not name:
            raise ValueError("the container list was not in the expected shape")
        if not image:
            continue  # a pod's infra container has no image of its own; it is not a container to check
        try:
            repo_digests = None if digests.strip() in ("", "null") else json.loads(digests)
        except json.JSONDecodeError as exc:
            raise ValueError("the image digests were not in the expected shape") from exc
        rows.append({"name": name, "image": image, "digests": local_digests(repo_digests),
                     "has_digests": bool(repo_digests)})
    return rows


def registry_script(images: list[ImageRef], timeout: int = PER_REQUEST_TIMEOUT) -> str:
    calls = "\n".join(
        f"check {shlex.quote(img.ref)} {shlex.quote(img.registry)} {shlex.quote(img.repo)} {shlex.quote(img.tag)}"
        for img in images)
    return REGISTRY_SCRIPT % {"t": timeout, "calls": calls}


def parse_registry(out: str) -> dict[str, tuple[str, str]]:
    """label -> (http code, digest). Lines that are not three fields are ignored."""
    answers: dict[str, tuple[str, str]] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            answers[parts[0]] = (parts[1].strip(), parts[2].strip())
    return answers


def classify(local: set[str], code: str | None, remote_digest: str) -> str:
    """One state word key for a container that is not pinned and has a local digest."""
    if code == "200":
        if not remote_digest.startswith("sha256:"):
            return "unknown"
        return "current" if remote_digest in local else "newer"
    if code in ("401", "403"):
        return "private"
    if code == "429":
        return "rate"
    if code in (None, "", "000"):
        return "offline"
    if code == "404":
        return "missing"
    return "unknown"


def build_rows(listing: list[dict[str, Any]], answers: dict[str, tuple[str, str]] | None) -> list[dict[str, Any]]:
    """The rows for the card: one per container, with its state key and word."""
    rows = []
    for item in listing:
        image = ImageRef(item["image"])
        if image.pinned:
            state = "pinned"
        elif image.local or not item["has_digests"]:
            state = "local"
        elif answers is None:
            state = "skipped"
        else:
            code, digest = answers.get(item["image"], (None, ""))
            state = classify(item["digests"], code, digest)
        rows.append({"name": item["name"], "image": item["image"], "state": state, "word": STATE_WORDS[state]})
    return rows


class ImageUpdateChecker:
    """Daily image check per container host, cached. A host that fails is shown as failed and tried again later."""

    def __init__(self, run_ssh: RunSsh, clock: Callable[[], float] = time.time):
        self._run_ssh = run_ssh
        self._clock = clock
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {}

    def read(self, hosts: dict[str, str]) -> dict[str, Any]:
        """The hosts as the card shows them (no SSH targets). Cached results are reused; a host due is checked now."""
        with self._lock:
            now = self._clock()
            for name, target in hosts.items():
                st = self._state.get(name)
                if st is None or st["target"] != target or now >= st["next_at"]:
                    self._state[name] = self._check(target, now)
            return {"hosts": [{"host": n, **{k: v for k, v in self._state[n].items() if k in PUBLIC}}
                              for n in hosts if n in self._state]}

    def _check(self, target: str, now: float) -> dict[str, Any]:
        try:
            listing = parse_list(self._run_ssh(target, LIST_CMD, 10))
        except Exception:  # an SSH or shape error is shown as "could not be read", never as up to date
            return {"target": target, "ok": False, "error": "The container list could not be read.", "rows": [],
                    "checked_at": now, "next_at": now + RETRY_AFTER_FAILURE_S}
        needs = {}
        for item in listing:
            image = ImageRef(item["image"])
            if not image.pinned and not image.local and item["has_digests"]:
                needs[image.ref] = image
        answers: dict[str, tuple[str, str]] | None = None
        if needs and len(needs) <= MAX_CONTAINERS:
            encoded = base64.b64encode(registry_script(list(needs.values())).encode()).decode()
            try:
                answers = parse_registry(self._run_ssh(target, f"echo {encoded} | base64 -d | sh",
                                                       min(120, 20 + 15 * len(needs))))
            except Exception:
                answers = {}  # every image that needed the registry then shows that it did not answer
        rows = build_rows(listing, answers)
        return {"target": target, "ok": True, "error": None, "rows": rows,
                "checked_at": now, "next_at": now + CHECK_SECONDS}
