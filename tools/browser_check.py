"""Opens the page in headless Chromium with sample data and checks it. Writes screenshots to docs/screenshots/.

Usage (from the repo root):  python3 tools/browser_check.py
Needs: pip install playwright && python3 -m playwright install chromium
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


def main():
    SHOTS.mkdir(parents=True, exist_ok=True)
    srv, url = serve_static()
    with sync_playwright() as p:
        browser = p.chromium.launch()

        # 1. Dark desktop overview
        ctx, page, errors = new_page(browser, 1280, 1000, theme="dark")
        install_routes(page)
        page.goto(url)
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
        page.goto(url)
        page.wait_for_selector("text=vm_example_a")
        bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
        check("light: light background applied", bg in ("rgb(245, 248, 252)",), bg)
        page.screenshot(path=str(SHOTS / "overview-light.png"), full_page=True)
        check("light: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

        # 3. Phone width
        ctx, page, errors = new_page(browser, 390, 844, theme="dark")
        install_routes(page)
        page.goto(url)
        page.wait_for_selector("text=vm_example_a")
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        check("phone: no horizontal page overflow", overflow <= 0, f"overflow {overflow}px")
        page.screenshot(path=str(SHOTS / "phone-dark.png"), full_page=True)
        check("phone: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

        # 4. Disk panel opens from a row, closes with Escape
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page)
        page.goto(url)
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
        page.goto(url)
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
        page.goto(url)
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
        page.goto(url)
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
        page.goto(url)
        page.wait_for_selector("text=<img src=x", timeout=5000)
        check("hostile name shown as literal text", "<b>boom</b>" in page.inner_text("#ct-body"))
        check("hostile name does not run script", page.evaluate("window.__xss === undefined"))
        check("hostile host error shown as text", "<b>boom</b>" in page.inner_text("#ct-notice") or "<b>boom</b>" in page.inner_text("#ct-body"))
        ctx.close()

        # 9. One section failing keeps the others and marks old data
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page, overrides={"/api/disks": (403, "Proxmox refused access (HTTP 403). The token needs Sys.Audit on the node.")})
        page.goto(url)
        page.wait_for_selector("text=vm_example_a")
        check("disk error shows its own notice naming Sys.Audit", "Sys.Audit" in page.inner_text("#disks-notice"))
        check("VMs still load when disks fail", page.locator("#vms-body .card").count() == 4)
        ctx.close()

        # 11. Sections collapse and the choice is remembered
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page)
        page.goto(url)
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
        page.goto(url)
        page.wait_for_selector("text=Datastore.Audit")
        check("empty storage names Datastore.Audit", "Datastore.Audit" in page.inner_text("#storage-body"))
        ctx.close()

        # 12. Unknown disk health is not shown as healthy; PASSED still is
        unknown = json.loads(json.dumps(S.DISKS))
        unknown[0]["health"] = "UNKNOWN"
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page, overrides={"/api/disks": {"items": unknown}})
        page.goto(url)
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
        page.goto(url)
        page.wait_for_selector("#ct-body tbody tr")
        install_routes(page, overrides={"/api/containers": (500, "container query failed")})
        page.evaluate("refreshAll()")
        page.wait_for_selector("#ct-notice .notice")
        check("containers failure keeps the old rows", page.locator("#ct-body tbody tr").count() == 4)
        check("containers failure marks rows old", page.locator("#ct-body tbody tr.old").count() == 4)
        check("containers failure says data is from an earlier time", "Showing data from" in page.inner_text("#ct-notice") and "No data yet" not in page.inner_text("#ct-notice"))
        check("containers failure adds Needs attention item", "Containers not refreshing" in page.inner_text("#attention-block"))
        ctx.close()

        browser.close()
    srv.shutdown()
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
