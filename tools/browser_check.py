"""Opens the page in headless Chromium with sample data and checks it. Writes screenshots to docs/screenshots/.

Usage (from the repo root):  python3 tools/browser_check.py
Needs: pip install -r requirements-dev.txt && python3 -m playwright install chromium
"""
import json
import pathlib
import sys
import threading
import functools
import http.server

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import sample_data as S  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import load_bookmarks  # noqa: E402

BOOKMARKS = load_bookmarks(ROOT / "bookmarks.example.json")
SHOTS = ROOT / "docs" / "screenshots"
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (f" ({detail})" if detail else ""))


def serve_static():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT / "static"))
    handler.log_message = lambda *a, **k: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/index.html"


def install_routes(page, overrides=None, actions=None):
    overrides = overrides or {}
    replies = {
        "/api/host": S.HOST, "/api/vms": S.VMS, "/api/disks": {"items": S.DISKS},
        "/api/storage": S.STORAGE, "/api/containers": S.HOSTS,
        "/api/bookmarks": BOOKMARKS,
    }
    replies.update(overrides)

    def handle(route, request):
        path = request.url.split("?")[0].split("127.0.0.1:")[1].split("/", 1)[1]
        path = "/" + path
        if "/logs" in path:
            return route.fulfill(json={"host": "x", "container": "x", "tail": 150, "logs": S.LOGS})
        if request.method == "POST":
            if actions is not None:
                actions.append((request.method, path))
            return route.fulfill(json={"ok": True})
        value = replies.get(path)
        if isinstance(value, tuple):
            status, body = value
            return route.fulfill(status=status, json={"detail": body})
        if value is None:
            return route.fulfill(status=404, json={"detail": "not found"})
        return route.fulfill(json=value)

    page.route("**/api/**", handle)


def new_page(browser, width, height, theme=None):
    ctx = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=1)
    if theme:
        ctx.add_init_script(f"localStorage.setItem('homelab_theme', '{theme}')")
    page = ctx.new_page()
    errors = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    return ctx, page, errors


def overflow_of(page):
    return page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")


def bookmarks_checks(browser, url):
    links_url, metrics_url = url, url + "#metrics"
    total = sum(len(g["links"]) for g in BOOKMARKS["groups"])

    # B1. Both tabs, both themes, desktop and phone. overview-dark, overview-light and phone-dark come from checks 1 to 3.
    for theme in ("dark", "light"):
        for size, width, height in (("", 1280, 900), ("-phone", 390, 844)):
            name = f"bookmarks{size}-{theme}"
            ctx, page, errors = new_page(browser, width, height, theme=theme)
            install_routes(page)
            page.goto(links_url)
            page.wait_for_selector("a.tile")
            check(f"{name}: every link is shown", page.locator("a.tile").count() == total)
            check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
            page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)
            check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
            ctx.close()
    ctx, page, errors = new_page(browser, 390, 844, theme="light")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("text=vm_example_a")
    page.screenshot(path=str(SHOTS / "phone-light.png"), full_page=True)
    ctx.close()

    # B2. Which address opens which tab
    for tail, tab in (("", "bookmarks"), ("#bookmarks", "bookmarks"), ("#unknown", "bookmarks"), ("#metrics", "metrics"),
                      ("#top", "metrics"), ("#disks", "metrics"), ("#containers", "metrics")):
        ctx, page, errors = new_page(browser, 1280, 800, theme="dark")
        install_routes(page)
        page.goto(url + tail)
        page.wait_for_selector("a.tile" if tab == "bookmarks" else "#vms-body .card")
        other = "metrics" if tab == "bookmarks" else "bookmarks"
        check(f"/{tail} opens {tab}", page.get_attribute(f"#tab-{tab}", "aria-current") == "page"
              and page.get_attribute(f"#tab-{other}", "aria-current") is None
              and page.is_visible("#top") == (tab == "metrics") and page.is_visible("#links-view") == (tab == "bookmarks"))
        if tail in ("#disks", "#containers"):
            page.wait_for_timeout(200)
            seen = page.evaluate("id => { const r = document.querySelector(id + ' h2').getBoundingClientRect(); return [r.top, scrollY]; }", tail)
            check(f"/{tail} shows that section once the data is in", 100 < seen[0] < 800 and seen[1] > 0, f"heading at {seen[0]:.0f}px")
        check(f"/{tail}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

    # B2b. Tab switch, jump links, Back button
    ctx, page, errors = new_page(browser, 1280, 800, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("#vms-body .card")
    check("Bookmarks is first in the tab switch, /#metrics shows Metrics", page.locator("nav.tabs a").all_inner_texts() == ["Bookmarks", "Metrics"] and page.is_visible("#top") and not page.is_visible("#links-view"))
    check("Metrics tab is marked as current", page.get_attribute("#tab-metrics", "aria-current") == "page")
    page.keyboard.press("/")
    check("/ does nothing new on Metrics", page.evaluate("document.activeElement === document.body"))
    page.locator("#disks-body tbody tr").first.click()
    page.click("#tab-bookmarks")
    page.wait_for_selector("a.tile")
    check("tab click opens Bookmarks at /#bookmarks", page.url.endswith("#bookmarks") and not page.is_visible("#top"))
    check("open disk panel closes with the tab switch", not page.is_visible("#disk-drawer"))
    check("Bookmarks hides Metrics controls", not any(page.is_visible(s) for s in ("nav.sections", "#filter", "#status", "#refresh-btn")))
    page.go_back()
    page.wait_for_selector("#top")
    check("Back returns to Metrics with its controls", page.is_visible("#top") and all(page.is_visible(s) for s in ("nav.sections", "#filter", "#status", "#refresh-btn")))
    page.locator("nav.sections a", has_text="Containers").click()
    check("Jump to link stays on Metrics", page.is_visible("#top") and page.url.endswith("#containers"))
    page.click("#tab-bookmarks")
    page.go_back()
    page.wait_for_timeout(200)
    box = page.locator("#containers").bounding_box()
    check("Back to a section link shows that section below the header", 100 <= box["y"] < 800, f"y={box['y']}")
    for width in (1280, 900, 390):
        page.set_viewport_size({"width": width, "height": 800})
        page.locator("nav.sections a", has_text="Disks").click()
        page.wait_for_timeout(100)
        gap = page.evaluate("""() => {
            const header = document.querySelector("header.top"), stuck = getComputedStyle(header).position === "sticky";
            return document.querySelector("#disks h2").getBoundingClientRect().top - (stuck ? header.offsetHeight : 0);
        }""")
        check(f"{width}px: Jump to shows the section heading, not under the header", 0 <= gap < 60, f"gap {gap:.0f}px")
    check("tabs: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # B3. Link attributes, search and keyboard
    ctx, page, errors = new_page(browser, 1280, 800, theme="dark")
    install_routes(page)
    ctx.route("http://192.0.2.20:8080/**", lambda route: route.fulfill(body="opened"))
    page.goto(links_url)
    page.wait_for_selector("a.tile")
    attrs = page.eval_on_selector_all("a.tile", "els => els.map(a => [a.target, a.rel, new URL(a.href).protocol])")
    check("links open in a new tab with noopener noreferrer", all(a[:2] == ["_blank", "noopener noreferrer"] and a[2] in ("http:", "https:") for a in attrs))
    page.keyboard.press("/")
    check("/ focuses the search box without typing it", page.evaluate("document.activeElement.id") == "link-search" and page.input_value("#link-search") == "")
    page.keyboard.type("BOOK")
    check("search matches name and purpose, any letter case", page.locator("a.tile").count() == 1 and "Example books" in page.inner_text("a.tile"))
    check("search shows how many match", "1 of 5" in page.inner_text("#links-view"))
    with ctx.expect_page() as opened:
        page.keyboard.press("Enter")
    opened.value.wait_for_url("http://192.0.2.20:8080/")
    check("Enter opens the first match in a new tab", opened.value.evaluate("window.opener === null") and page.url == links_url)
    opened.value.close()
    page.keyboard.press("Tab")
    check("Tab from the search box reaches Theme, then the first link", page.evaluate("document.activeElement.id") == "theme-btn")
    page.keyboard.press("Tab")
    check("focused link has a visible ring", page.evaluate("document.activeElement.matches('a.tile') && getComputedStyle(document.activeElement).outlineStyle") == "solid")
    page.fill("#link-search", "192.0.2.30")
    check("search finds addresses, in links and background services", page.locator("a.tile").count() == 1 and page.locator(".apis div").count() == 2)
    page.fill("#link-search", "no such thing")
    check("no match says so", "No links match" in page.inner_text("#links-view"))
    page.focus("#link-search")
    page.keyboard.press("Escape")
    check("Esc clears the search", page.input_value("#link-search") == "" and page.locator("a.tile").count() == total)
    page.keyboard.press("Enter")
    page.wait_for_timeout(200)
    check("Enter with an empty search opens nothing", len(ctx.pages) == 1)
    check("search: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # B4. No bookmarks yet, and a broken file. Metrics keeps working in both.
    broken = (500, "bookmarks.json is not valid JSON (line 7). Fix the file and reload. The Metrics tab is not affected.")
    for label, reply, text in (
        ("no file", {"groups": [], "services": []}, "No bookmarks yet"),
        ("broken file", broken, "Bookmarks could not be loaded. bookmarks.json is not valid JSON (line 7). Fix the file"),
        ("odd reply", {"hello": 1}, "unexpected reply"),
    ):
        ctx, page, errors = new_page(browser, 1280, 800, theme="dark")
        install_routes(page, overrides={"/api/bookmarks": reply})
        page.goto(links_url)
        page.wait_for_selector(f"#links-view >> text={text.split('.')[0]}")
        check(f"{label}: Bookmarks says so", text in page.inner_text("#links-view"))
        page.click("#tab-metrics")
        page.wait_for_selector("#vms-body .card")
        check(f"{label}: Metrics is not affected", page.locator("#vms-body .card").count() == 4 and "Updated" in page.inner_text("#status"))
        ctx.close()

    # B5. Text from the file is shown as text, and only http(s) links are made
    evil = "<img src=x onerror=\"window.__xss=1\">"
    hostile = {"groups": [{"name": evil, "links": [
        {"name": evil, "note": evil, "url": "http://192.0.2.1/" + "long" * 60, "mark": "<b>"},
        {"name": "Script link", "note": "", "url": "javascript:window.__xss=1", "mark": "SL"}]}],
        "services": [{"name": evil, "note": evil, "address": evil}]}
    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page, overrides={"/api/bookmarks": hostile})
    page.goto(links_url)
    page.wait_for_selector("a.tile")
    check("hostile bookmark text is literal", page.locator("#links-view img").count() == 0 and "<img src=x" in page.inner_text("a.tile"))
    check("hostile bookmark runs no script", page.evaluate("window.__xss === undefined"))
    check("a non-http address gets no link and is named", page.locator("a.tile").count() == 1 and "Script link" in page.inner_text("#links-view .notice"))
    check("long text does not widen the phone page", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    ctx.close()


def main():
    SHOTS.mkdir(parents=True, exist_ok=True)
    srv, url = serve_static()
    metrics_url = url + "#metrics"
    with sync_playwright() as p:
        browser = p.chromium.launch()

        # 1. Dark desktop overview
        ctx, page, errors = new_page(browser, 1280, 1000, theme="dark")
        install_routes(page)
        page.goto(metrics_url)
        page.wait_for_selector("text=vm_example_a")
        check("dark: VM cards rendered", page.locator("#vms-body .card").count() == 4)
        check("dark: attention lists high memory", "vm_example_c memory 100%" in page.inner_text("#attention-block"))
        check("dark: containers table has 4 rows", page.locator("#ct-body tbody tr").count() == 4)
        link = page.locator("a[href^='http://192.0.2.10:11434']").first
        check("container port is a clickable http link", link.count() == 1 and link.get_attribute("href") == "http://192.0.2.10:11434/")
        page.screenshot(path=str(SHOTS / "overview-dark.png"), full_page=True)
        check("dark: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

        # 2. Light desktop
        ctx, page, errors = new_page(browser, 1280, 1000, theme="light")
        install_routes(page)
        page.goto(metrics_url)
        page.wait_for_selector("text=vm_example_a")
        bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
        check("light: light background applied", bg in ("rgb(245, 248, 252)",), bg)
        page.screenshot(path=str(SHOTS / "overview-light.png"), full_page=True)
        check("light: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

        # 3. Phone width
        ctx, page, errors = new_page(browser, 390, 844, theme="dark")
        install_routes(page)
        page.goto(metrics_url)
        page.wait_for_selector("text=vm_example_a")
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        check("phone: no horizontal page overflow", overflow <= 0, f"overflow {overflow}px")
        page.screenshot(path=str(SHOTS / "phone-dark.png"), full_page=True)
        check("phone: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

        # 4. Disk panel opens from a row, closes with Escape
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page)
        page.goto(metrics_url)
        page.wait_for_selector("#disks-body tbody tr")
        page.locator("#disks-body tbody tr").first.click()
        check("disk drawer opens", page.is_visible("#disk-drawer"))
        check("disk drawer shows Serial and PHASE 2 note", "EX-0001" in page.inner_text("#disk-drawer") and "PHASE 2" in page.inner_text("#disk-drawer"))
        page.screenshot(path=str(SHOTS / "disk-detail-dark.png"))
        page.keyboard.press("Escape")
        check("disk drawer closes with Escape", not page.is_visible("#disk-drawer"))
        check("missing disk values say not reported", "not reported" in page.inner_text("#disks-body"))
        ctx.close()

        # 5. Confirm dialog and VM action
        actions = []
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page, actions=actions)
        page.goto(metrics_url)
        page.wait_for_selector("#vms-body .card")
        page.locator("#vms-body .card", has_text="vm_example_b").get_by_role("button", name="Reboot").click()
        check("reboot asks for confirmation", page.is_visible("#confirm-modal") and "vm_example_b" in page.inner_text("#confirm-title"))
        page.keyboard.press("Escape")
        check("Escape cancels confirmation without sending", not page.is_visible("#confirm-modal") and not actions)
        page.locator("#vms-body .card", has_text="vm_example_b").get_by_role("button", name="Reboot").click()
        page.click("#confirm-ok")
        page.wait_for_timeout(300)
        check("confirmed reboot sends one POST to the VM path", any(m == "POST" and p.endswith("/api/vms/110/reboot") for m, p in actions), str(actions))
        ctx.close()

        # 6. Logs viewer: pause and line count
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page)
        page.goto(metrics_url)
        page.wait_for_selector("#ct-body tbody tr")
        page.locator("#ct-body tbody tr", has_text="app_example_d").get_by_role("button", name="Logs").click()
        page.wait_for_selector("text=model loaded")
        check("logs show text", "model loaded" in page.inner_text("#logs-output"))
        page.click("#logs-pause")
        check("logs pause button toggles to Resume", page.inner_text("#logs-pause") == "Resume")
        page.select_option("#logs-tail", "50")
        page.screenshot(path=str(SHOTS / "logs-dark.png"))
        page.click("#logs-close")
        check("logs close", not page.is_visible("#logs-modal"))
        ctx.close()

        # 7. Filter narrows VMs and containers
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page)
        page.goto(metrics_url)
        page.wait_for_selector("#vms-body .card")
        page.fill("#filter", "app_example_d")
        check("filter hides non-matching containers", page.locator("#ct-body tbody tr").count() == 1)
        check("filter hides non-matching VMs", "No matching VMs" in page.inner_text("#vms-body"))
        ctx.close()

        # 8. Hostile names and text are shown as text, never run
        evil = "<img src=x onerror=\"window.__xss=1\"><b>boom</b>"
        hostile = json.loads(json.dumps(S.HOSTS))
        hostile["hosts"][0]["containers"][0]["name"] = evil
        hostile["hosts"][0]["containers"][0]["ports"] = [{"host_port": 1, "container_port": 1, "protocol": "tcp"}]
        hostile["hosts"][1] = {"host": "container-host-b", "host_ip": "192.0.2.11", "ok": False, "error": evil, "containers": []}
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page, overrides={"/api/containers": hostile})
        page.goto(metrics_url)
        page.wait_for_selector("text=<img src=x", timeout=5000)
        check("hostile name shown as literal text", "<b>boom</b>" in page.inner_text("#ct-body"))
        check("hostile name does not run script", page.evaluate("window.__xss === undefined"))
        check("hostile host error shown as text", "<b>boom</b>" in page.inner_text("#ct-notice") or "<b>boom</b>" in page.inner_text("#ct-body"))
        ctx.close()

        # 9. One section failing keeps the others and marks old data
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page, overrides={"/api/disks": (403, "Proxmox refused access (HTTP 403). The token needs Sys.Audit on the node.")})
        page.goto(metrics_url)
        page.wait_for_selector("text=vm_example_a")
        check("disk error shows its own notice naming Sys.Audit", "Sys.Audit" in page.inner_text("#disks-notice"))
        check("VMs still load when disks fail", page.locator("#vms-body .card").count() == 4)
        ctx.close()

        # 11. Sections collapse and the choice is remembered
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page)
        page.goto(metrics_url)
        page.wait_for_selector("#vms-body .card")
        page.locator("#vms .collapse-btn").click()
        check("section collapses on Hide", not page.is_visible("#vms-body"))
        page.reload()
        page.wait_for_selector("#vms .collapse-btn")
        check("collapsed section stays collapsed after reload", not page.is_visible("#vms-body"))
        page.locator("#vms .collapse-btn").click()
        check("section expands again on Show", page.is_visible("#vms-body"))
        check("collapse section: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

        # 10. Storage empty message names the permission
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page, overrides={"/api/storage": {"items": [], "message": "No storage is visible to this token. The token needs Datastore.Audit on /storage."}})
        page.goto(metrics_url)
        page.wait_for_selector("text=Datastore.Audit")
        check("empty storage names Datastore.Audit", "Datastore.Audit" in page.inner_text("#storage-body"))
        ctx.close()

        # 12. Unknown disk health is not shown as healthy; PASSED still is
        unknown = json.loads(json.dumps(S.DISKS))
        unknown[0]["health"] = "UNKNOWN"
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page, overrides={"/api/disks": {"items": unknown}})
        page.goto(metrics_url)
        page.wait_for_selector("#disks-body tbody tr")
        unknown_cls = page.locator("#disks-body .badge", has_text="UNKNOWN").get_attribute("class") or ""
        passed_cls = page.locator("#disks-body .badge", has_text="PASSED").first.get_attribute("class") or ""
        check("UNKNOWN disk health has no green badge", "running" not in unknown_cls.split(), unknown_cls)
        check("PASSED disk health still shows green", "running" in passed_cls.split(), passed_cls)
        check("unknown health: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

        # 13. Whole /api/containers failure keeps rows, marks them old, and says so
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page)
        page.goto(metrics_url)
        page.wait_for_selector("#ct-body tbody tr")
        install_routes(page, overrides={"/api/containers": (500, "container query failed")})
        page.evaluate("refreshAll()")
        page.wait_for_selector("#ct-notice .notice")
        check("containers failure keeps the old rows", page.locator("#ct-body tbody tr").count() == 4)
        check("containers failure marks rows old", page.locator("#ct-body tbody tr.old").count() == 4)
        check("containers failure says data is from an earlier time", "Showing data from" in page.inner_text("#ct-notice") and "No data yet" not in page.inner_text("#ct-notice"))
        check("containers failure adds Needs attention item", "Containers not refreshing" in page.inner_text("#attention-block"))
        ctx.close()

        bookmarks_checks(browser, url)
        browser.close()
    srv.shutdown()
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
