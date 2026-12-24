"""Gives links their icons in one go, through the running dashboard. Uses only the Python standard library.

Usage, on the server:  python3 tools/load_icons.py icons.json --person NAME [--url http://127.0.0.1:8000] [--dry-run]

--person is the admin's name (or person id). The PIN is asked for at a hidden prompt; it is not stored or printed.

icons.json maps a link name to a built-in icon, an image file next to icons.json, or both themes:

    {
      "Example music": "music",
      "Example player": {"icon": "player.png", "backing": "fill"},
      "Example books": {"icon": "books-blue.png", "icon_dark": "books-white.png", "backing": "dark"}
    }

"backing" is what is behind the image: light, dark or fill (none). Leave it out to let the page choose.
Links that are not in icons.json stay as they are. Running it twice changes nothing.
"""
import argparse
import getpass
import http.cookiejar
import json
import pathlib
import sys
import urllib.error
import urllib.request

KEYS = ("icon", "icon_dark", "backing")


def make_opener():
    """Keeps the session cookie from sign-in. No proxy: this talks to the dashboard on this machine or network."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def call(opener, url, method="GET", body=None, headers=None):
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    with opener.open(request, timeout=30) as reply:
        return json.load(reply)


def sign_in(opener, url, person):
    """Signs in as an admin. The PIN comes from a hidden prompt, so it is never in the shell history or the output."""
    people = call(opener, f"{url}/api/people/public")["items"]
    wanted = person.strip().lower()
    match = [p for p in people if wanted in (p["id"].lower(), p["name"].strip().lower())]
    if len(match) != 1:
        names = ", ".join(p["name"] for p in people) or "nobody yet"
        raise SystemExit(f"Stopped: no single person matches '{person}'. People on this dashboard: {names}")
    pin = getpass.getpass(f"PIN for {match[0]['name']}: ")
    reply = call(opener, f"{url}/api/session", "POST", json.dumps({"id": match[0]["id"], "pin": pin}).encode(),
                 {"Content-Type": "application/json"})
    if not reply["person"]["admin"]:
        raise SystemExit(f"Stopped: {match[0]['name']} is not an admin, so the icons cannot be saved.")


def load(plan_file, url, person, dry_run=False):
    """Signs in, uploads the images, then saves all changes at once. Returns how many links changed."""
    opener = make_opener()
    sign_in(opener, url, person)
    try:
        return apply(opener, plan_file, url, dry_run)
    finally:
        try:
            call(opener, f"{url}/api/session", "DELETE")
        except (OSError, ValueError):
            pass  # the session ends by itself; nothing to report


def apply(opener, plan_file, url, dry_run):
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    plan = {name: {"icon": item} if isinstance(item, str) else item for name, item in plan.items()}
    now = call(opener, f"{url}/api/bookmarks/settings")
    if now["data"] is None:
        raise SystemExit(f"Stopped: {now['error']}")
    links = [link for group in now["data"]["groups"] for link in group["links"]]
    missing = plan.keys() - {link["name"].strip() for link in links}
    if missing:
        raise SystemExit(f"Stopped, nothing changed. No link is named: {', '.join(sorted(missing))}")
    unknown = {key for item in plan.values() for key in item} - set(KEYS)
    if unknown:
        raise SystemExit(f"Stopped, nothing changed. Unknown settings: {', '.join(sorted(unknown))}")
    files = {item[key] for item in plan.values() for key in KEYS[:2] if pathlib.Path(item.get(key) or "").suffix}
    images = {file: (plan_file.parent / file).read_bytes() for file in files}  # all readable before any upload
    if dry_run:
        print(f"Ready: {len(plan)} links, {len(images)} images. Nothing was changed.")
        return 0
    uploaded = {file: call(opener, f"{url}/api/icons", "POST", data)["icon"] for file, data in images.items()}
    changed = 0
    for link in links:
        item = plan.get(link["name"].strip())
        if item is None:
            continue
        before = dict(link)
        for key in KEYS:
            link.pop(key, None)
            if item.get(key):
                link[key] = uploaded.get(item[key], item[key])
        changed += link != before
    if changed:
        body = json.dumps({"revision": now["revision"], "data": now["data"]}).encode()
        call(opener, f"{url}/api/bookmarks", "PUT", body)
    print(f"Done: {changed} links changed, {len(images)} images on the server.")
    return changed


def main():
    parser = argparse.ArgumentParser(description="Give dashboard links their icons.")
    parser.add_argument("plan", type=pathlib.Path, help="the icons.json file")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="where the dashboard answers")
    parser.add_argument("--person", required=True, help="the admin's name or person id, as on the sign-in page")
    parser.add_argument("--dry-run", action="store_true", help="check the files and names, change nothing")
    args = parser.parse_args()
    try:
        load(args.plan, args.url.rstrip("/"), args.person, args.dry_run)
    except urllib.error.HTTPError as exc:
        try:
            reason = json.load(exc)["detail"]
        except (ValueError, KeyError, TypeError):
            reason = exc.reason
        sys.exit(f"The dashboard refused (HTTP {exc.code}): {reason}")
    except (OSError, ValueError) as exc:
        sys.exit(f"Stopped: {exc}")


if __name__ == "__main__":
    main()
