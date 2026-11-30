"""Headless check of Kiro's "You can now:" next-step links in the chat webview:
the real ``chatHtml()`` document with ``acquireVsCodeApi`` stubbed, an assistant
row posted with the exact closing the Spec agent in kiro-cli 3.7.1 writes
(``kiro-spec://`` links), then: each link is a button (role=button, the
secondary-button colours), the list that holds nothing but buttons shows no
bullets, an ordinary link in the same message stays a link, and a click posts
``specAction`` with the link's URL and label instead of ``link``/``open``.

Usage: probe_spec_action_buttons.py [--shots <dir>]      (needs Playwright + Chromium)
"""

from __future__ import annotations

import argparse
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from probe_chat_webview import chat_html  # noqa: E402

CLOSING = (
    "The design includes 15 correctness properties for property-based testing.\n\n"
    "You can now:\n"
    "- [Generate Tech Design](kiro-spec://create?featureName=v2-agent-first&documentType=design)\n"
    "- [Generate Task List](kiro-spec://create?featureName=v2-agent-first&documentType=tasks)\n"
    "- [Analyze Requirements](kiro-spec://spec?featureName=v2-agent-first&action=analyze)\n\n"
    "See [the spec docs](https://kiro.dev/docs/specs/) for the workflow."
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", default=None)
    args = ap.parse_args()
    from playwright.sync_api import sync_playwright

    failures: list[str] = []

    def check(cond, msg):
        print(("ok   " if cond else "FAIL ") + msg)
        (failures.append(msg) if not cond else None)

    html = chat_html()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 460, "height": 700})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.set_content(html, wait_until="domcontentloaded")
        page.wait_for_function("() => window.__posted.some((m) => m.type === 'ready')")
        # The workbench's own colours, so the button styling has something to read.
        page.evaluate("""() => { const s = document.documentElement.style;
          s.setProperty('--vscode-button-secondaryBackground', 'rgb(60, 60, 60)'); s.setProperty('--vscode-button-secondaryForeground', 'rgb(240, 240, 240)');
          s.setProperty('--vscode-button-secondaryHoverBackground', 'rgb(90, 90, 90)'); s.setProperty('--vscode-textLink-foreground', 'rgb(50, 120, 220)'); }""")

        def post(m):
            page.evaluate("(m) => window.postMessage(m, '*')", m)

        post({"type": "tabs", "tabs": [{"id": 1, "title": "spec v2-agent-first: requirements", "running": False, "settings": {}}], "active": 1})
        post({"type": "user", "id": 1, "text": "Generate requirements"})
        post({"type": "row", "id": 1, "row": {"role": "assistant", "content": CLOSING, "ts": "", "cls": "", "meta": {}}})
        page.wait_for_selector(".row.assistant a.spec-action")

        buttons = page.evaluate("""() => [...document.querySelectorAll('.row.assistant a.spec-action')].map((a) => ({
            label: a.textContent, role: a.getAttribute('role'), url: a.dataset.specAction,
            bg: getComputedStyle(a).backgroundColor, color: getComputedStyle(a).color, display: getComputedStyle(a).display,
            bullet: getComputedStyle(a.parentElement).listStyleType }))""")
        check([b["label"] for b in buttons] == ["Generate Tech Design", "Generate Task List", "Analyze Requirements"], f"three buttons, Kiro's labels ({[b['label'] for b in buttons]})")
        check(all(b["role"] == "button" for b in buttons), "each is role=button")
        check(buttons[0]["url"] == "kiro-spec://create?featureName=v2-agent-first&documentType=design" and buttons[2]["url"] == "kiro-spec://spec?featureName=v2-agent-first&action=analyze", "the data-spec-action carries the link as written")
        check(all(b["bg"] == "rgb(60, 60, 60)" and b["color"] == "rgb(240, 240, 240)" and b["display"] == "inline-block" for b in buttons), f"painted as secondary buttons, not link text ({buttons[0]['bg']}, {buttons[0]['color']}, {buttons[0]['display']})")
        check(all(b["bullet"] == "none" for b in buttons), f"a list item that is only a button shows no bullet ({[b['bullet'] for b in buttons]})")
        plain = page.evaluate("() => { const a = document.querySelector('.row.assistant a.link'); return a ? { text: a.textContent, url: a.dataset.url, color: getComputedStyle(a).color, bg: getComputedStyle(a).backgroundColor } : null; }")
        check(plain and plain["url"] == "https://kiro.dev/docs/specs/" and plain["color"] == "rgb(50, 120, 220)" and plain["bg"] in ("rgba(0, 0, 0, 0)", "transparent"), f"an ordinary link in the same message is still a link ({plain})")
        if args.shots:
            page.screenshot(path=str(pathlib.Path(args.shots) / "chat-spec-action-buttons.png"))

        before = page.evaluate("() => window.__posted.length")
        page.click(".row.assistant li:nth-child(2) a.spec-action")
        page.wait_for_function(f"() => window.__posted.length > {before}")
        posted = page.evaluate(f"() => window.__posted.slice({before})")
        kinds = [m.get("type") for m in posted]
        check(kinds == ["specAction"], f"a click posts specAction and nothing else ({kinds})")
        check(posted[0].get("url") == "kiro-spec://create?featureName=v2-agent-first&documentType=tasks" and posted[0].get("label") == "Generate Task List" and posted[0].get("id") == 1, f"with the link, its label and the tab ({posted[0]})")
        busy = page.evaluate("() => document.querySelector('.row.assistant li:nth-child(2) a.spec-action').classList.contains('busy')")
        check(busy, "the clicked button goes busy (dimmed, not clickable) while the command starts")
        # The ordinary link still posts `link`.
        before = page.evaluate("() => window.__posted.length")
        page.click(".row.assistant a.link")
        page.wait_for_function(f"() => window.__posted.length > {before}")
        kinds = page.evaluate(f"() => window.__posted.slice({before}).map((m) => m.type)")
        check(kinds == ["link"], f"the https link posts link ({kinds})")
        check(not errors, f"no page errors ({errors})")
        browser.close()

    print("probe_spec_action_buttons: " + ("ok" if not failures else f"{len(failures)} failure(s)"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
