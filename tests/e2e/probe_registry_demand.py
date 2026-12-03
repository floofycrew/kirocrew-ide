"""Headless check against a REAL dashboard (no sign-in needed: the static chunks are public):
on KiroCrew 0.14+ `window.__kirocrew_modules` is NOT there after the page loads (the
registry chunk is lazy), and the mod's `demandHostModules` installs it by importing the
`shared-modules-<hash>.js` chunk a preloaded `first-load-*` chunk names; `sdkPicker` then
yields the App SDK's ProjectPicker. On a 0.13 host the registry is eager and the same call
returns it at once.

Usage: probe_registry_demand.py http://127.0.0.1:5476      (needs Playwright + Chromium)
"""

from __future__ import annotations

import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
HOSTPICKER = HERE.parent.parent / "spa" / "hostpicker.mjs"


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    base = sys.argv[1].rstrip("/")
    from playwright.sync_api import sync_playwright

    failures: list[str] = []

    def check(cond, msg):
        print(("ok   " if cond else "FAIL ") + msg)
        (failures.append(msg) if not cond else None)

    source = HOSTPICKER.read_text(encoding="utf-8")
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/", wait_until="load")
        page.wait_for_timeout(1500)   # the first-load chunks finish executing
        # The mod's own module, inlined (the dashboard's CSP allows inline scripts; a module import of a
        # foreign path does not survive its service worker), its exports parked on the window.
        page.add_script_tag(type="module", content=source + "\nwindow.__kideHP = { demandHostModules, sdkPicker, hostReact };")
        page.wait_for_function("() => window.__kideHP")
        version = page.evaluate("() => (document.querySelector('meta[name=\"kirocrew-version\"]') || {}).content || ''")
        carriers = page.evaluate("() => [...document.querySelectorAll('link[rel=\"modulepreload\"][href*=\"/assets/first-load-\"]')].map((l) => l.getAttribute('href'))")
        check(len(carriers) > 0, f"the dashboard preloads first-load chunks ({len(carriers)}); version meta {version!r}")
        before = page.evaluate("() => typeof window.__kirocrew_modules")
        print(f"info window.__kirocrew_modules before demand: {before}")
        result = page.evaluate(
            """async () => {
                const m = window.__kideHP;
                const t0 = performance.now();
                const mods = await m.demandHostModules(document, window);
                const ms = Math.round(performance.now() - t0);
                const picker = m.sdkPicker(mods, { scoped: true });
                const bare = m.sdkPicker(mods, { scoped: false });
                return { got: !!mods, keys: mods ? Object.keys(mods) : [], ms,
                         picker: typeof picker, pickerName: picker && picker.displayName, bare: typeof bare, bareName: bare && (bare.displayName || bare.name),
                         after: typeof window.__kirocrew_modules, react: !!(m.hostReact(window)) };
            }""",
        )
        print(f"info demand took {result['ms']} ms; registry keys: {result['keys']}")
        check(result["got"] and result["after"] == "object", "demandHostModules installs (or finds) the host's module registry")
        check("@kirocrew/app-sdk" in result["keys"] and "react" in result["keys"] and "react-dom" in result["keys"], "the registry carries the App SDK, react and react-dom")
        check(result["bare"] == "function", f"the App SDK exports ProjectPicker as a component ({result['bareName']})")
        check(result["picker"] == "function" and result["pickerName"] == "KirocrewIdeScopedProjectPicker", "the layer's scoped picker is built from it")
        check(result["react"], "hostReact finds react + react-dom with createRoot for the layer's own mount")
        if before == "undefined":
            print("info this host's registry is LAZY (0.14+): the demand was what installed it")
        else:
            print("info this host's registry was already present (eager, ≤ 0.13): the demand returned it as is")
        # Second call: nothing more to do, and still the same registry.
        again = page.evaluate("async () => { const m = window.__kideHP; const a = window.__kirocrew_modules; const b = await m.demandHostModules(document, window); return a === b; }")
        check(again, "a second demand returns the same registry object")
        check(not errors, f"no page errors ({errors[:3]})")
        browser.close()
    print("probe_registry_demand: " + ("ok" if not failures else f"{len(failures)} failure(s)"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
