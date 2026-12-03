"""Headless check of terminal paste against a REAL workbench (the engine's own port, so no
dashboard sign-in is needed), under the conditions of the KiroCrew desktop app: an Electron
user agent and `clipboard-read` DENIED (the app's permission handler denies it on purpose).

Control (no fix): Ctrl+V in the terminal runs the workbench's paste command, which calls
`navigator.clipboard.readText()`, which is denied, and the sticky "Unable to read from the
browser's clipboard" notification appears; nothing is pasted.
Fix (the hook's `kirocrew-ide-clipboard` script applied before the workbench boots, here
through an init script): `readText` is gone, no paste command is registered, Ctrl+V reaches
xterm's textarea and the native paste event lands the text in the terminal; no error.

Linux Chromium pastes natively on Ctrl+V (macOS: ⌘+V — the same workbench gate,
`BrowserFeatures.clipboard.readText`, decides both). The clipboard text is placed with the
page's `navigator.clipboard.writeText` while clipboard-write is granted; only read is denied.

Usage: probe_terminal_paste.py http://127.0.0.1:<engine-port>/kirocrew-ide/ <scratch-dir>   (a fresh sub-folder per run is made and removed)
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import time
import types
import uuid

HERE = pathlib.Path(__file__).resolve().parent
HOOK = HERE.parent.parent / "hook" / "__init__.py"
# A Linux Electron shell: the probe runs on Linux Chromium, whose native paste is Ctrl+V; a Mac UA would make the
# workbench expect ⌘ chords the host cannot deliver. The gate under test only reads "Electron/".
UA_ELECTRON = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) KiroCrew/1.2.0 Chrome/140.0.0.0 Electron/38.2.0 Safari/537.36"


def fix_script() -> str:
    sys.modules.setdefault("floofy", types.ModuleType("floofy"))
    spec = importlib.util.spec_from_file_location("kirocrew_ide_hook_probe_tp", str(HOOK))
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    script = (hook.TERMINAL_PASTE_SCRIPT % "auto").strip()
    return script[script.index(">") + 1:script.rindex("</script>")]


def run_case(pw, base: str, folder: str, *, with_fix: bool, marker: str, check) -> None:
    browser = pw.chromium.launch()
    context = browser.new_context(viewport={"width": 1300, "height": 850}, user_agent=UA_ELECTRON, permissions=["clipboard-write"])
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    if with_fix:
        page.add_init_script(fix_script())
    page.goto(base + "?folder=" + folder, wait_until="domcontentloaded")
    page.wait_for_selector(".monaco-workbench", timeout=60000)
    page.wait_for_timeout(2500)
    # A folder this browser profile has not trusted gets the workspace-trust dialog (or, with a
    # terminal to restore, the "requires executing code" one); trust it — it is a scratch folder.
    for _ in range(3):
        trust = page.query_selector(".monaco-dialog-box .monaco-button:has-text(\"Yes, I trust\"), .monaco-dialog-box .monaco-button:has-text(\"Trust Folder\")")
        if trust is None:
            break
        trust.click()
        page.wait_for_timeout(1500)
    page.click(".monaco-workbench", force=True)
    has_read = page.evaluate("() => !!(navigator.clipboard && navigator.clipboard.readText)")
    check(has_read is (not with_fix), f"[{'fix' if with_fix else 'control'}] navigator.clipboard.readText {'absent' if with_fix else 'present'} in the workbench page")
    # A terminal: the palette is the one way that needs no keybinding knowledge.
    page.keyboard.press("F1")
    try:
        page.wait_for_selector(".quick-input-widget input", timeout=15000)
    except Exception:
        print("info palette did not open; dialogs:", page.evaluate("() => [...document.querySelectorAll('.monaco-dialog-box')].map((d) => d.textContent.slice(0, 160))"))
        print("info quick input:", page.evaluate("() => { const q = document.querySelector('.quick-input-widget'); return q ? getComputedStyle(q).display + ' ' + q.getAttribute('style') : 'none-el'; }"))
        print("info active:", page.evaluate("() => document.activeElement && (document.activeElement.className || document.activeElement.tagName)"))
        raise
    page.fill(".quick-input-widget input", ">Terminal: Create New Terminal")
    page.wait_for_function("() => { const r = document.querySelector('.quick-input-list .monaco-list-row'); return r && /^Terminal: Create New Terminal(Ctrl|⌃|⌘|$)/.test(r.textContent); }", timeout=10000)
    page.keyboard.press("Enter")
    try:
        page.wait_for_selector(".terminal-wrapper .xterm textarea", state="attached", timeout=30000)   # xterm's textarea is hidden by design
    except Exception:
        print("info terminal did not appear; notifications:", page.evaluate("() => [...document.querySelectorAll('.notification-list-item-message')].map((n) => n.textContent.slice(0, 120))"))
        print("info panel:", page.evaluate("() => ({ wrappers: document.querySelectorAll('.terminal-wrapper').length, xterm: document.querySelectorAll('.xterm').length, quick: !!document.querySelector('.quick-input-widget[style*=\"display: block\"]') })"))
        raise
    page.wait_for_timeout(3000)   # the shell's prompt
    page.focus(".terminal-wrapper .xterm textarea")
    # The clipboard holds a shell command that leaves a file behind; a paste that reaches the shell
    # followed by Enter creates it (renderer-agnostic: the terminal may paint on a canvas).
    witness = os.path.join(folder, "pasted-" + marker)
    page.evaluate("(t) => navigator.clipboard.writeText(t)", "touch " + witness)
    # The workbench's paste command is Ctrl+Shift+V on Linux (Ctrl/⌘+V elsewhere); the browser's own
    # native paste on Linux is Ctrl+V. The control exercises the command, the fix the native route.
    page.keyboard.press("Control+Shift+V" if not with_fix else "Control+v")
    page.wait_for_timeout(1200)
    page.keyboard.press("Enter")
    deadline = time.time() + 6
    while time.time() < deadline and not os.path.exists(witness):
        time.sleep(0.25)
    pasted = os.path.exists(witness)
    notice = page.evaluate("() => [...document.querySelectorAll('.notification-list-item-message')].map((n) => n.textContent).join(' | ')")
    error_shown = "Unable to read from the browser's clipboard" in notice
    if with_fix:
        check(pasted, "[fix] Ctrl+V pasted the clipboard into the terminal through xterm's native paste (the pasted command ran)")
        check(not error_shown, f"[fix] no clipboard error notification ({notice[:120]!r})")
    else:
        check(error_shown, f"[control] the desktop app's symptom reproduces on the paste command: {notice[:160]!r}")
        check(not pasted, "[control] and nothing was pasted")
    check(not [e for e in errors if "clipboard" not in e.lower()], f"no unrelated page errors ({errors[:2]})")
    browser.close()


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    base = sys.argv[1] if sys.argv[1].endswith("/") else sys.argv[1] + "/"
    folder = sys.argv[2]
    from playwright.sync_api import sync_playwright

    failures: list[str] = []

    def check(cond, msg):
        print(("ok   " if cond else "FAIL ") + msg)
        (failures.append(msg) if not cond else None)

    import shutil
    with sync_playwright() as pw:
        for with_fix in (False, True):
            # A folder of its own per run: the engine restores a workspace's terminals across loads, and a
            # restored terminal would pre-empt the dialog and the paste target this run sets up itself.
            run_dir = os.path.join(folder, "run-" + uuid.uuid4().hex[:8])
            os.makedirs(run_dir, exist_ok=True)
            try:
                run_case(pw, base, run_dir, with_fix=with_fix, marker="kide-paste-" + uuid.uuid4().hex[:8], check=check)
            finally:
                shutil.rmtree(run_dir, ignore_errors=True)
    print("probe_terminal_paste: " + ("ok" if not failures else f"{len(failures)} failure(s)"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
