"""Every section that shows data must have its source read on load and on refresh. A static check of the page."""
import re
from pathlib import Path

PAGE = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
# Sections that do not read through SOURCES: the warning strip, clean-up (reads when asked) and the
# internet speed card, which is drawn from the smart home read.
NO_SOURCE = {"attention-block", "cleanup", "speed"}


def body(start: str, end: str) -> str:
    return PAGE.split(start, 1)[1].split(end, 1)[0]


def names(constant: str) -> set[str]:
    return set(re.findall(r'"(\w+)"', body(f"const {constant} = [", "]")))


def section_sources() -> dict[str, str]:
    return dict(re.findall(r'(\w+): "(\w+)"', body("const SECTION_SOURCE = {", "};")))


def loaded_by_refresh_all() -> set[str]:
    code = body("function refreshAll() {", "\n}")
    loaded = set(re.findall(r'refresh\("(\w+)"\)', code))
    for constant in re.findall(r"\.\.\.([A-Z_]+)", code) + re.findall(r"([A-Z_]+)\.forEach\(refresh\)", code):
        loaded |= names(constant)
    for listed in re.findall(r"\[([^\]]*)\]\.map\(refresh\)", code):
        loaded |= set(re.findall(r'"(\w+)"', listed))
    return loaded


def test_every_data_section_has_a_source():
    sections = set(re.findall(r'<section class="block[^"]*" id="([\w-]+)"', PAGE))
    assert sections - NO_SOURCE == set(section_sources())


def test_every_section_source_is_loaded():
    assert set(section_sources().values()) - loaded_by_refresh_all() == set()


def test_cards_do_not_hold_up_or_fail_the_page():
    assert not names("CARD_SOURCES") & names("MAIN_SOURCES")
    assert "CARD_SOURCES" not in body("function updateStatus() {", "\n}")


def test_the_cards_are_on_the_services_tab():
    services = body('<main id="services-view"', "</main>")
    infrastructure = body('<main id="top"', "</main>")
    # "arr" is one data source with a card each for Sonarr and Radarr.
    # "imageUpdates" draws its container card inside the Updates section ("updates").
    cards = [c for key in names("CARD_SOURCES") for c in {"arr": ["sonarr", "radarr"], "imageUpdates": ["updates"]}.get(key, [key])]
    for card in cards:
        assert f'id="{card}"' in services and f'id="{card}"' not in infrastructure
        assert f'href="#{card}"' in body('aria-label="Service cards"', "</nav>")
