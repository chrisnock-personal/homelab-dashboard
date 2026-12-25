"""docs/api.md lists every /api/ route the app registers, and no route that does not exist (issue #127).
Reads the routes from the app; no request is made. Sample data only."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROW = re.compile(r"^\| (GET|POST|PUT|PATCH|DELETE) \| `(/api/[^`]+)` \|", re.MULTILINE)


def documented(text):
    return set(ROW.findall(text))


def registered(app):
    found = set()
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/"):
            continue
        for method in getattr(route, "methods", None) or ():
            if method not in ("HEAD", "OPTIONS"):
                found.add((method, path))
    return found


def test_every_api_route_is_documented_and_nothing_extra(client_factory):
    text = (ROOT / "docs" / "api.md").read_text(encoding="utf-8")
    listed = documented(text)
    real = registered(client_factory().app)
    assert listed, "docs/api.md has no route rows"
    assert real - listed == set(), f"not documented: {sorted(real - listed)}"
    assert listed - real == set(), f"documented but not in the app: {sorted(listed - real)}"


def test_the_readme_links_to_the_reference():
    assert "docs/api.md" in (ROOT / "README.md").read_text(encoding="utf-8")
