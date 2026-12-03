"""Terminal paste in the KiroCrew desktop app: the served workbench page removes
`navigator.clipboard.readText` in an Electron shell (the desktop app denies
`clipboard-read` on purpose), so the workbench registers no terminal paste command
and ⌘/Ctrl+V falls through to xterm's native paste. A browser keeps the API;
`terminal_native_paste: off` injects nothing; `on` hides it everywhere.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(HERE, "..", "hook", "__init__.py")


def _load():
    sys.modules.setdefault("floofy", types.ModuleType("floofy"))
    spec = importlib.util.spec_from_file_location("kirocrew_ide_hook_tp", HOOK)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook


class _Ctx:
    def __init__(self, config):
        self.config = config


def main():
    hook = _load()
    html = "<html><head><title>x</title></head><body></body></html>"
    hook._ctx = None
    assert hook._terminal_paste_mode() == "auto"
    out = hook._inject_terminal_paste(html)
    assert out.count('id="kirocrew-ide-clipboard"') == 1 and out.index('id="kirocrew-ide-clipboard"') < out.index("</head>")
    assert 'var MODE = "auto";' in out
    assert hook._inject_terminal_paste(out) == out, "idempotent"
    assert hook._inject_terminal_paste("<p>no head</p>") == "<p>no head</p>"
    for raw, expected in ((None, "auto"), ("on", "on"), (" OFF ", "off"), ("sometimes", "auto"), (1, "auto")):
        hook._ctx = _Ctx({hook.TERMINAL_PASTE_KEY: raw} if raw is not None else {})
        assert hook._terminal_paste_mode() == expected, (raw, hook._terminal_paste_mode())
    hook._ctx = _Ctx({hook.TERMINAL_PASTE_KEY: "off"})
    assert hook._inject_terminal_paste(html) == html, "off: nothing injected"
    hook._ctx = _Ctx({hook.TERMINAL_PASTE_KEY: "on"})
    assert 'var MODE = "on";' in hook._inject_terminal_paste(html)
    hook._ctx = None

    node = shutil.which("node")
    if node:
        # Run the script against stand-in realms: an Electron shell loses readText, a browser keeps
        # it, `on` hides it in a browser too, and a realm without the Clipboard API is left alone.
        CHROME = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
        ELECTRON = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) KiroCrew/1.2.0 Chrome/140.0.0.0 Electron/38.2.0 Safari/537.36"
        cases = [
            ("auto", ELECTRON, True, "gone"),
            ("auto", CHROME, True, "kept"),
            ("on", CHROME, True, "gone"),
            ("auto", ELECTRON, False, "absent"),
            ("auto", "Mozilla/5.0 Electron/44 kiroCrewRelayWindow", True, "gone"),
        ]
        runner = r"""
const vm = require("vm");
const fs = require("fs");
const template = fs.readFileSync(process.argv[2], "utf8");
const cases = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const out = [];
for (const c of cases) {
  const body = template.replace('var MODE = "%s";', 'var MODE = "' + c.mode + '";');
  const ctx = { navigator: { userAgent: c.ua } };
  if (c.api) {
    function Clipboard() {}
    Clipboard.prototype.readText = function () { return Promise.resolve("x"); };
    Clipboard.prototype.writeText = function () { return Promise.resolve(); };
    ctx.Clipboard = Clipboard;
    ctx.navigator.clipboard = new Clipboard();
  }
  ctx.Object = Object; ctx.String = String; ctx.RegExp = RegExp;
  vm.runInNewContext(body, ctx);
  const cb = ctx.navigator.clipboard;
  out.push(!cb ? "absent" : typeof cb.readText === "function" ? "kept" : "gone");
  if (cb) out.push(typeof cb.writeText);   // writeText is never touched
}
process.stdout.write(JSON.stringify(out));
"""
        script = hook.TERMINAL_PASTE_SCRIPT.strip()
        body = script[script.index(">") + 1:script.rindex("</script>")]
        tmp = tempfile.mkdtemp(prefix="kide-paste-")
        try:
            paths = {}
            for fname, text in (("seed.js", body), ("run.js", runner), ("cases.json", json.dumps([{"mode": m, "ua": ua, "api": api} for m, ua, api, _ in cases]))):
                paths[fname] = os.path.join(tmp, fname)
                with open(paths[fname], "w", encoding="utf-8") as fh:
                    fh.write(text)
            res = subprocess.run([node, paths["run.js"], paths["seed.js"], paths["cases.json"]], check=True, capture_output=True, text=True)
            got = json.loads(res.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        it = iter(got)
        for mode, ua, api, expected in cases:
            state = next(it)
            assert state == expected, "mode=%s ua=%r api=%s: %s, expected %s" % (mode, ua[:40], api, state, expected)
            if api:
                assert next(it) == "function", "writeText untouched"
        print("script: Electron shell loses readText, a browser keeps it, `on` hides it anywhere, writeText untouched (%d cases, node)" % len(cases))
    print("terminal_paste_test: ok")


if __name__ == "__main__":
    main()
