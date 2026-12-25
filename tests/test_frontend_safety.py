"""Static checks on the single page: it must build DOM with textContent, never with raw HTML sinks."""
import re
from pathlib import Path

PAGE = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
BANNED = ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"]


def test_no_raw_html_sinks():
    for token in BANNED:
        assert token not in PAGE, f"found {token}"


def test_only_http_links_are_built():
    assert 'protocol !== "http:"' in PAGE and 'protocol !== "https:"' in PAGE


def test_page_has_mobile_viewport_and_phone_layout():
    assert 'name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"' in PAGE
    assert re.search(r"@media \(max-width:720px\)", PAGE)


def test_no_sign_in_or_private_addresses_in_page():
    assert not re.search(r"\b192\.168\.\d+\.\d+\b", PAGE)
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", PAGE)
