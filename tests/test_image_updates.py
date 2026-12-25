"""Container image update check (#26, second slice). Fake SSH and a fake curl only; nothing reaches a registry."""

import base64
import os
import shutil
import stat
import subprocess
import textwrap

import pytest

import image_updates as iu

LIST = "\n".join([
    "web|nginx:stable|" + '["docker.io/library/nginx@sha256:aaa111"]',
    "notes|example/notes:latest|" + '["docker.io/example/notes@sha256:bbb222"]',
    "db|postgres:16.2|" + '["docker.io/library/postgres@sha256:ccc333"]',
    "tool|local/tool:latest|null",
    "private|registry.example.net:5000/team/app:edge|" + '["registry.example.net:5000/team/app@sha256:ddd444"]',
    "",
])


class FakeSsh:
    """Answers the list command with LIST and the registry script with the given lines."""

    def __init__(self, registry_out="", fail_list=False, fail_registry=False):
        self.registry_out = registry_out
        self.fail_list = fail_list
        self.fail_registry = fail_registry
        self.calls = []

    def __call__(self, target, command, timeout):
        self.calls.append((target, command))
        if command == iu.LIST_CMD:
            if self.fail_list:
                raise RuntimeError("ssh refused")
            return LIST
        if self.fail_registry:
            raise RuntimeError("ssh refused")
        return self.registry_out


def states(rows):
    return {r["name"]: r["state"] for r in rows}


def registry_lines(**codes):
    """codes: label -> (http code, digest) for the three registry images."""
    return "\n".join(f"{label}\t{code}\t{digest}" for label, (code, digest) in codes.items()) + "\n"


GOOD = registry_lines(**{
    "nginx:stable": ("200", "sha256:aaa111"),          # same digest as local: up to date
    "example/notes:latest": ("200", "sha256:new999"),  # newer in the registry
    "registry.example.net:5000/team/app:edge": ("401", ""),  # private, needs a sign-in
})


def test_pinned_and_local_images_are_not_asked_about():
    ssh = FakeSsh(GOOD)
    result = iu.ImageUpdateChecker(ssh, clock=lambda: 0).read({"lab": "deploy@192.0.2.10"})
    rows = result["hosts"][0]["rows"]
    assert states(rows)["db"] == "pinned"
    assert states(rows)["tool"] == "local"
    script = [c for t, c in ssh.calls if c != iu.LIST_CMD][0]
    decoded = base64.b64decode(script.split()[1]).decode()
    assert "postgres" not in decoded and "local/tool" not in decoded


def test_newer_current_private_and_word_text():
    ssh = FakeSsh(GOOD)
    rows = iu.ImageUpdateChecker(ssh, clock=lambda: 0).read({"lab": "deploy@192.0.2.10"})["hosts"][0]["rows"]
    st = states(rows)
    assert st["web"] == "current" and st["notes"] == "newer" and st["private"] == "private"
    words = {r["name"]: r["word"] for r in rows}
    assert words["notes"] == "Newer image available"
    assert words["web"] == "Up to date"
    assert words["private"] == "Can't check: the registry needs a sign-in"


def test_rate_limit_is_shown_as_cant_check():
    ssh = FakeSsh(registry_lines(**{"nginx:stable": ("429", ""), "example/notes:latest": ("429", ""),
                                    "registry.example.net:5000/team/app:edge": ("429", "")}))
    rows = iu.ImageUpdateChecker(ssh, clock=lambda: 0).read({"lab": "x"})["hosts"][0]["rows"]
    assert states(rows)["web"] == "rate" and states(rows)["notes"] == "rate"
    assert "current" not in states(rows).values()


def test_no_internet_is_shown_as_cant_check_never_up_to_date():
    # curl prints nothing and no code when the registry cannot be reached
    ssh = FakeSsh("")
    rows = iu.ImageUpdateChecker(ssh, clock=lambda: 0).read({"lab": "x"})["hosts"][0]["rows"]
    st = states(rows)
    assert st["web"] == "offline" and st["notes"] == "offline"
    assert "current" not in st.values()


def test_registry_ssh_failure_is_not_up_to_date():
    ssh = FakeSsh(fail_registry=True)
    rows = iu.ImageUpdateChecker(ssh, clock=lambda: 0).read({"lab": "x"})["hosts"][0]["rows"]
    assert "current" not in states(rows).values() and "newer" not in states(rows).values()


def test_host_that_cannot_be_listed_is_shown_as_not_read():
    ssh = FakeSsh(fail_list=True)
    host = iu.ImageUpdateChecker(ssh, clock=lambda: 0).read({"lab": "deploy@192.0.2.10"})["hosts"][0]
    assert host["ok"] is False and host["rows"] == []
    assert "deploy@192.0.2.10" not in str(host)  # the SSH target never reaches the page


def test_unknown_digest_from_registry_is_not_up_to_date():
    ssh = FakeSsh(registry_lines(**{"nginx:stable": ("200", ""), "example/notes:latest": ("404", ""),
                                    "registry.example.net:5000/team/app:edge": ("403", "")}))
    st = states(iu.ImageUpdateChecker(ssh, clock=lambda: 0).read({"lab": "x"})["hosts"][0]["rows"])
    assert st["web"] == "unknown" and st["notes"] == "missing" and st["private"] == "private"


def test_checked_once_a_day_then_again():
    now = [1000.0]
    ssh = FakeSsh(GOOD)
    checker = iu.ImageUpdateChecker(ssh, clock=lambda: now[0])
    checker.read({"lab": "x"})
    checker.read({"lab": "x"})  # within the day: cached
    assert sum(1 for _, c in ssh.calls if c == iu.LIST_CMD) == 1
    now[0] += iu.CHECK_SECONDS + 1
    checker.read({"lab": "x"})
    assert sum(1 for _, c in ssh.calls if c == iu.LIST_CMD) == 2


def test_failed_host_is_tried_again_after_an_hour():
    now = [0.0]
    ssh = FakeSsh(fail_list=True)
    checker = iu.ImageUpdateChecker(ssh, clock=lambda: now[0])
    checker.read({"lab": "x"})
    now[0] += 60
    checker.read({"lab": "x"})
    assert sum(1 for _, c in ssh.calls if c == iu.LIST_CMD) == 1
    now[0] += iu.RETRY_AFTER_FAILURE_S
    checker.read({"lab": "x"})
    assert sum(1 for _, c in ssh.calls if c == iu.LIST_CMD) == 2


def test_too_many_images_are_not_checked_and_say_so():
    many = "\n".join(f"c{i}|example/app{i}:latest|" + f'["docker.io/example/app{i}@sha256:{i:03d}"]' for i in range(iu.MAX_CONTAINERS + 1))

    class Ssh:
        calls = 0

        def __call__(self, target, command, timeout):
            Ssh.calls += 1
            return many

    rows = iu.ImageUpdateChecker(Ssh(), clock=lambda: 0).read({"lab": "x"})["hosts"][0]["rows"]
    assert {r["state"] for r in rows} == {"skipped"}
    assert Ssh.calls == 1  # no registry request at all


def test_bad_list_shape_is_not_read():
    with pytest.raises(ValueError):
        iu.parse_list("no separator here")


def test_image_names_are_split_for_docker_hub_and_private_registries():
    hub = iu.ImageRef("nginx:stable")
    assert (hub.registry, hub.repo, hub.tag) == ("registry-1.docker.io", "library/nginx", "stable")
    private = iu.ImageRef("registry.example.net:5000/team/app:edge")
    assert (private.registry, private.repo, private.tag) == ("registry.example.net:5000", "team/app", "edge")
    assert iu.ImageRef("postgres:16.2").pinned
    assert iu.ImageRef("postgres@sha256:abc").pinned
    assert not iu.ImageRef("nginx:stable").pinned


def test_a_hostile_image_name_is_quoted_not_run():
    script = iu.registry_script([iu.ImageRef("evil;touch /tmp/pwned:1.0x")])
    assert "check 'evil;touch /tmp/pwned:1.0x' " in script  # one quoted argument, never a command


def _fake_curl(bindir, code_for_manifest):
    """A curl that answers like a registry: a token for Docker Hub, then headers and a code for the manifest."""
    path = bindir / "curl"
    path.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        case "$*" in
          *auth.docker.io*) echo '{{"token":"tok123"}}' ;;
          *manifests*)
            case "$*" in
              *Bearer\\ tok123*) echo "HTTP/2 200" ;;
            esac
            echo "CODE {code_for_manifest}" ;;
        esac
        """))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
def test_registry_script_runs_under_sh_with_a_fake_curl(tmp_path):
    """The shell logic itself: the anonymous token, the code and the digest line. No network."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _fake_curl(bindir, "429")
    images = [iu.ImageRef("nginx:stable")]
    script = iu.registry_script(images)
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"}
    out = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=30).stdout
    answers = iu.parse_registry(out)
    assert answers == {"nginx:stable": ("429", "")}


def test_pod_infra_containers_with_no_image_are_skipped_not_fatal():
    out = "\n".join([
        "pod-abc-infra||null",
        "web|nginx:stable|" + '["docker.io/library/nginx@sha256:aaa111"]',
        "",
    ])
    rows = iu.parse_list(out)
    assert [r["name"] for r in rows] == ["web"]


def test_localhost_images_are_built_locally_and_never_sent_to_a_registry():
    assert iu.ImageRef("localhost/tool:latest").local
    assert iu.ImageRef("localhost:5000/tool:latest").local
    assert not iu.ImageRef("registry.example.net/tool:latest").local
    listing = iu.parse_list("tool|localhost/tool:latest|" + '["localhost/tool@sha256:eee555"]')
    rows = iu.build_rows(listing, None)
    assert rows[0]["state"] == "local"
    calls = []
    list_out = "tool|localhost/tool:latest|" + '["localhost/tool@sha256:eee555"]' + "\n"

    def ssh(target, command, timeout):
        calls.append(command)
        assert command == iu.LIST_CMD, "the registry step must not run for a locally built image"
        return list_out

    out = iu.ImageUpdateChecker(ssh, clock=lambda: 1000.0).read({"lab": "lab-target"})
    assert out["hosts"][0]["rows"][0]["state"] == "local"
    assert calls == [iu.LIST_CMD]


def test_registry_script_fetches_a_ghcr_token_for_ghcr_and_lscr_images():
    script = iu.registry_script([iu.ImageRef("ghcr.io/owner/app:latest"), iu.ImageRef("lscr.io/linuxserver/sonarr:latest")])
    assert "https://ghcr.io/token?scope=repository:$repo:pull" in script
    assert "lscr.io" in script


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
def test_ghcr_public_image_gets_a_token_and_a_private_one_still_needs_sign_in(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    path = bindir / "curl"
    path.write_text(textwrap.dedent("""\
        #!/bin/sh
        case "$*" in
          *ghcr.io/token*) echo '{"token":"ghtok"}' ;;
          */v2/linuxserver/sonarr/manifests*)
            case "$*" in
              *Bearer\\ ghtok*) echo "HTTP/2 200"; echo "Docker-Content-Digest: sha256:new999" ;;
            esac
            echo "CODE 200" ;;
          */v2/owner/private/manifests*) echo "CODE 401" ;;
        esac
        """))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    images = [iu.ImageRef("lscr.io/linuxserver/sonarr:latest"), iu.ImageRef("ghcr.io/owner/private:latest")]
    script = iu.registry_script(images)
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"}
    out = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=30).stdout
    answers = iu.parse_registry(out)
    assert answers["lscr.io/linuxserver/sonarr:latest"] == ("200", "sha256:new999")
    assert answers["ghcr.io/owner/private:latest"] == ("401", "")
