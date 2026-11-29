"""Quick input position: the served workbench page seeds VS Code's own "Align
Quick Input Center" state (APPLICATION-scope `workbench.quickInput.viewState`
in IndexedDB vscode-web-state-db-global / ItemTable) once per browser, so the
command palette opens centred instead of over the title bar, where it collided
with the layer's bar. A browser that positioned the quick input itself (a drag,
an alignment, a double-click reset stored as {"done":true}) is never touched;
`quick_input_position: top` keeps the stock placement and injects nothing.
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
    spec = importlib.util.spec_from_file_location("kirocrew_ide_hook_qi", HOOK)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook


class _Ctx:
    def __init__(self, config):
        self.config = config


def main():
    hook = _load()
    html = "<html><head><title>x</title></head><body></body></html>"

    # Default (no config): the seed is spliced into the head, once.
    hook._ctx = None
    assert hook._quick_input_position() == "center"
    out = hook._inject_quick_input_seed(html)
    assert out.count('id="kirocrew-ide-quick-input"') == 1, "script spliced once"
    assert out.index('id="kirocrew-ide-quick-input"') < out.index("</head>"), "in the head"
    assert hook._inject_quick_input_seed(out) == out, "idempotent"
    assert hook._inject_quick_input_seed("<p>no head</p>") == "<p>no head</p>", "no head -> untouched"

    # The config key: center (default) | top (stock: no seed); junk falls back to center.
    for raw, expected in ((None, "center"), ("center", "center"), ("top", "top"), (" TOP ", "top"),
                          ("middle", "center"), (3, "center"), ("", "center")):
        hook._ctx = _Ctx({hook.QUICK_INPUT_POSITION_KEY: raw} if raw is not None else {})
        assert hook._quick_input_position() == expected, (raw, hook._quick_input_position())
    hook._ctx = _Ctx({hook.QUICK_INPUT_POSITION_KEY: "top"})
    assert hook._inject_quick_input_seed(html) == html, "stock position: nothing injected"
    assert hook._inject_quick_input_seed(html, position="center") != html
    hook._ctx = None

    script = hook.QUICK_INPUT_SEED_SCRIPT
    for needle in ("workbench.quickInput.viewState", "vscode-web-state-db-global", "ItemTable", hook.QUICK_INPUT_SEED_MARK):
        assert needle in script, needle
    # The state is exactly what the engine's setAlignment("center") stores: top = 25% of the
    # container's height, left = its horizontal centre, as fractions; done marks a settled drag.
    assert hook.QUICK_INPUT_CENTER_STATE == {"top": 0.25, "left": 0.5, "done": True}
    assert "var STATE = " + json.dumps(json.dumps(hook.QUICK_INPUT_CENTER_STATE)) + ";" in script, \
        "a JS string literal of the JSON: ItemTable values are the strings the workbench's storage keeps"
    # APPLICATION scope: always the default store, whatever profile the window boots into.
    assert 'indexedDB.open("vscode-web-state-db-global")' in script
    assert "userDataProfiles" not in script, "no per-profile store choice for application-scope state"
    assert script.index("store.get(MARK)") < script.index("store.get(KEY)"), "the mark is checked before the state is read"

    # Run the seed against a stand-in IndexedDB and check what lands in the store.
    node = shutil.which("node")
    if node:
        body = script.strip()
        body = body[body.index(">") + 1:body.rindex("</script>")]
        cases = [
            # (label, store before, store after)
            ("fresh browser", {}, {hook.QUICK_INPUT_VIEW_STATE_KEY: json.dumps(hook.QUICK_INPUT_CENTER_STATE), hook.QUICK_INPUT_SEED_MARK: "1"}),
            ("the user dragged it", {hook.QUICK_INPUT_VIEW_STATE_KEY: '{"top":0.6,"left":0.3,"done":true}'},
             {hook.QUICK_INPUT_VIEW_STATE_KEY: '{"top":0.6,"left":0.3,"done":true}', hook.QUICK_INPUT_SEED_MARK: "1"}),
            ("the user reset it (double-click)", {hook.QUICK_INPUT_VIEW_STATE_KEY: '{"done":true}'},
             {hook.QUICK_INPUT_VIEW_STATE_KEY: '{"done":true}', hook.QUICK_INPUT_SEED_MARK: "1"}),
            ("already seeded, state since removed", {hook.QUICK_INPUT_SEED_MARK: "1"}, {hook.QUICK_INPUT_SEED_MARK: "1"}),
        ]
        runner = r"""
const vm = require("vm");
const body = require("fs").readFileSync(process.argv[2], "utf8");
const cases = JSON.parse(require("fs").readFileSync(process.argv[3], "utf8"));
const out = [];
for (const c of cases) {
  const table = Object.assign({}, c.before);
  const req = (result) => { const r = { result }; setTimeout(() => r.onsuccess && r.onsuccess(), 0); return r; };
  const store = { get: (k) => req(k in table ? table[k] : undefined), put: (v, k) => { table[k] = v; return req(k); } };
  const tx = { objectStore: () => store };
  const db = { objectStoreNames: { contains: () => true }, transaction: () => tx, close: () => { if (tx.oncomplete) tx.oncomplete(); } };
  const open = { result: db };
  const ctx = { indexedDB: { open: () => { setTimeout(() => open.onsuccess && open.onsuccess(), 0); return open; } }, setTimeout, JSON };
  vm.runInNewContext(body, ctx);
  out.push(table);
}
setTimeout(() => process.stdout.write(JSON.stringify(out)), 50);
"""
        tmp = tempfile.mkdtemp(prefix="kide-qi-")
        try:
            paths = {}
            for fname, text in (("seed.js", body), ("run.js", runner),
                                ("cases.json", json.dumps([{"before": b} for _, b, _ in cases]))):
                paths[fname] = os.path.join(tmp, fname)
                with open(paths[fname], "w", encoding="utf-8") as fh:
                    fh.write(text)
            res = subprocess.run([node, paths["run.js"], paths["seed.js"], paths["cases.json"]],
                                 check=True, capture_output=True, text=True)
            tables = json.loads(res.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        for (label, _, expected), got in zip(cases, tables):
            assert got == expected, "%s: store %r, expected %r" % (label, got, expected)
        print("seed script writes the centre only into a browser with no position of its own (%d cases, node)" % len(cases))

    real = os.environ.get("KIDE_WORKBENCH_HTML")
    if real and os.path.exists(real):
        with open(real, encoding="utf-8") as fh:
            doc = fh.read()
        assert "Content-Security-Policy" not in doc, "engine document grew a CSP: re-pin the seed"
        hook._ctx = None
        out = hook._inject_quick_input_seed(doc)
        assert out.count("<script") == doc.count("<script") + 1
        print("real workbench.html: ok")
    print("quick_input_seed_test: ok")


if __name__ == "__main__":
    main()
