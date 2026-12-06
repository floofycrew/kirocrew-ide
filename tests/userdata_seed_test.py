"""The user-settings mirror: a profile's settings follow you to a new dashboard origin.

The web workbench keeps settings.json and keybindings.json of every profile in
the browser's IndexedDB user-data store, per origin, and the engine has no copy.
A browser that reaches the dashboard under a new origin (the Remote Crew tunnel
landed on another loopback port, another browser, the desktop app after its
storage moved) got the profile list and the folder's profile from the other
seeds and then loaded the profile empty: stock colour theme, no "Use for New
Windows" default (2026-12-06). The served document now reports the files this
browser changed (`POST profiles/userdata`) and, before the workbench opens the
store, seeds the host's copy of a file into a browser that never held one and
adopts a later edit into a browser whose own copy was not edited since its last
reconcile. A copy edited here, or held before any reconcile, is never replaced,
and a file removed here is not brought back.

Host side under Python; the injected script under node against stand-ins of the
browser globals (an IndexedDB that serves requests in order, like the real one).
"""

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(HERE, "..", "hook", "__init__.py")


def _load():
    sys.modules.setdefault("floofy", types.ModuleType("floofy"))
    spec = importlib.util.spec_from_file_location("kirocrew_ide_hook_userdata", HOOK)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook


class _Request:
    def __init__(self, body, host="localhost:7781"):
        self._body = body
        self.headers = {"Host": host}

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _Config:
    def __init__(self, values=None):
        self.values = values or {}

    def get(self, key, default=None):
        return self.values.get(key, default)


RUNNER = r"""
const vm = require("vm");
const fs = require("fs");
const script = fs.readFileSync(process.argv[2], "utf8");
const cases = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

// An IndexedDB stand-in that keeps the one property the seed relies on: requests on a
// database are served in the order they were made, each callback on a later tick.
function makeIndexedDB(initial) {
  const dbs = {};   // name -> {version, stores: {store: Map}}
  if (initial) dbs["vscode-web-db"] = { version: 3, stores: { "vscode-userdata-store": new Map(Object.entries(initial).map(([k, v]) => [k, new TextEncoder().encode(v)])) } };
  const queue = [];
  let draining = false;
  const drain = () => { if (draining) return; draining = true; setTimeout(function step() { const job = queue.shift(); if (!job) { draining = false; return; } job(); setTimeout(step, 0); }, 0); };
  const later = (fn) => { queue.push(fn); drain(); };
  const connection = (name) => {
    const record = dbs[name];
    return {
      objectStoreNames: { contains: (s) => Object.prototype.hasOwnProperty.call(record.stores, s) },
      createObjectStore: (s) => { record.stores[s] = new Map(); },
      close() {},
      transaction(storeName, mode) {
        if (!record.stores[storeName]) throw new Error("NotFoundError");
        const map = record.stores[storeName];
        const tx = { pending: 0 };
        const settle = () => later(() => { if (tx.pending === 0 && !tx.done) { tx.done = true; tx.oncomplete && tx.oncomplete(); } });
        const request = (compute) => {
          const r = {}; tx.pending += 1;
          later(() => { r.result = compute(); tx.pending -= 1; r.onsuccess && r.onsuccess(); settle(); });
          return r;
        };
        tx.objectStore = () => ({
          getKey: (k) => request(() => (map.has(k) ? k : undefined)),
          get: (k) => request(() => map.get(k)),
          getAllKeys: () => request(() => Array.from(map.keys())),
          put: (v, k) => { if (mode !== "readwrite") throw new Error("ReadOnlyError"); return request(() => { map.set(k, v); return k; }); },
        });
        settle();
        return tx;
      },
    };
  };
  return {
    dbs,
    open(name) {
      const o = {};
      later(() => {
        if (!dbs[name]) {
          dbs[name] = { version: 1, stores: {} };
          o.result = connection(name);
          let aborted = false;
          o.transaction = { abort() { aborted = true; } };
          o.onupgradeneeded && o.onupgradeneeded();
          if (aborted) { delete dbs[name]; o.onerror && o.onerror(); return; }
        }
        o.result = connection(name);
        o.onsuccess && o.onsuccess();
      });
      return o;
    },
  };
}

(async () => {
  const out = [];
  for (const c of cases) {
    const ls = Object.assign({}, c.ls || {});
    const idb = makeIndexedDB(c.browser);
    const posts = [];
    const channels = [];
    const listeners = {};
    const ctx = {
      indexedDB: idb,
      localStorage: { getItem: (k) => (k in ls ? ls[k] : null), setItem: (k, v) => { ls[k] = String(v); } },
      fetch: (url, init) => { posts.push({ url, body: JSON.parse(init.body), credentials: init.credentials }); const sent = Object.keys(JSON.parse(init.body).files);
        return Promise.resolve({ ok: c.postOk !== false, json: () => Promise.resolve({ ok: true, accepted: sent, changed: sent.length }) }); },
      BroadcastChannel: function (name) { this.name = name; channels.push(this); },
      document: { visibilityState: "visible", addEventListener: (t, fn) => { listeners[t] = fn; } },
      TextEncoder, TextDecoder, setTimeout, clearTimeout, JSON, Object, Array, RegExp, Promise, String,
    };
    const wait = (ms) => new Promise((r) => setTimeout(r, ms));
    // `loads`: the same browser (same store, same localStorage) loads the document that many times.
    for (let i = 0; i < (c.loads || 1); i++) { vm.runInNewContext(script, ctx); await wait(60); }
    if (c.thenEdit) {
      const map = idb.dbs["vscode-web-db"].stores["vscode-userdata-store"];
      for (const [k, v] of Object.entries(c.thenEdit)) map.set(k, new TextEncoder().encode(v));
      channels.forEach((ch) => ch.onmessage && ch.onmessage({ data: [] }));
      await wait(1700);
    }
    const db = idb.dbs["vscode-web-db"];
    const store = db && db.stores["vscode-userdata-store"];
    const files = {};
    if (store) for (const [k, v] of store.entries()) files[k] = new TextDecoder().decode(v);
    out.push({ name: c.name, files, posts, synced: ls[c.syncKey] ? JSON.parse(ls[c.syncKey]) : null,
               channel: channels.map((ch) => ch.name), dbVersion: db ? db.version : null, storeNames: db ? Object.keys(db.stores) : null });
  }
  process.stdout.write(JSON.stringify(out));
})();
"""


def _script_body(html):
    start = html.index('<script id="kirocrew-ide-userdata">') + len('<script id="kirocrew-ide-userdata">')
    return html[start:html.index("</script>", start)]


def _fingerprint(text):
    """The script's fingerprint, mirrored: length + ":" + djb2 over UTF-16 code units, unsigned hex."""
    h = 5381
    data = text.encode("utf-16-le")
    for i in range(0, len(data), 2):
        unit = data[i] | (data[i + 1] << 8)
        h = ((h << 5) + h + unit) & 0xFFFFFFFF
    return "%d:%x" % (len(data) // 2, h)


def main():
    hook = _load()
    tmp = tempfile.mkdtemp(prefix="kide-userdata-")
    try:
        dirs = os.path.join(tmp, "profiles")
        os.makedirs(os.path.join(dirs, "-422143cd"))
        record_path = os.path.join(tmp, "state", "userdata.json")
        vsc = "/User/profiles/-422143cd/settings.json"
        gone = "/User/profiles/-1111/settings.json"
        theme = '{ "workbench.colorTheme": "Ayu Mirage" }'

        # --- which paths are mirrored -------------------------------------------------
        for good in ("/User/settings.json", "/User/keybindings.json", vsc, "/User/profiles/4b57311b/keybindings.json"):
            assert hook._userdata_profile(good) is not None, good
        for bad in ("/User/machineid", "/User/profiles/../settings.json", "/User/profiles/vsc/settings.json",
                    "/User/snippets/a.json", "/User/settings.json/x", "User/settings.json", "/User/settings.jsonx",
                    "/User/caches/CachedConfigurations/user/localhost:7781/configuration.json", None, 7):
            assert hook._userdata_profile(bad) is None, bad
        assert hook._userdata_profile("/User/settings.json") == "" and hook._userdata_profile(vsc) == "-422143cd"

        # --- recording a report -------------------------------------------------------
        accepted, changed = hook._record_userdata(
            {"/User/settings.json": '{ "window.newWindowProfile": "vsc" }', vsc: theme, gone: "{}",
             "/User/machineid": "abc", "/User/keybindings.json": 5, "/User/profiles/-422143cd/keybindings.json": "x" * (hook.USERDATA_MAX_BYTES + 1)},
            source="localhost:7780", path=record_path, dirs_path=dirs)
        assert accepted == sorted(["/User/settings.json", vsc]), accepted   # no folder, not mirrored, not text, too big: dropped
        assert changed == 2
        assert stat.S_IMODE(os.stat(record_path).st_mode) == 0o600, oct(os.stat(record_path).st_mode)
        record = hook._read_userdata(record_path)
        assert record[vsc]["text"] == theme and record[vsc]["from"] == "localhost:7780" and record[vsc]["at"] > 0
        accepted, changed = hook._record_userdata({vsc: theme}, source="localhost:7781", path=record_path, dirs_path=dirs)
        assert accepted == [vsc] and changed == 0, "identical text is accepted and changes nothing"
        assert hook._read_userdata(record_path)[vsc]["from"] == "localhost:7780"
        assert hook._recorded_userdata(record_path, dirs) == {"/User/settings.json": '{ "window.newWindowProfile": "vsc" }', vsc: theme}
        shutil.rmtree(os.path.join(dirs, "-422143cd"))
        assert hook._recorded_userdata(record_path, dirs) == {"/User/settings.json": '{ "window.newWindowProfile": "vsc" }'}, \
            "a profile without its data folder is not seeded"
        os.makedirs(os.path.join(dirs, "-422143cd"))
        with open(record_path, "w", encoding="utf-8") as fh:
            fh.write("not json")
        assert hook._read_userdata(record_path) == {}, "a damaged record reads as empty"

        # --- the routes ---------------------------------------------------------------
        class _Ctx:
            data_dir = os.path.join(tmp, "data")
            config = _Config()
        os.makedirs(_Ctx.data_dir)
        hook._ctx = _Ctx()
        hook._state_path = lambda: os.path.join(_Ctx.data_dir, "server.json")
        hook.PROFILE_DIRS_PATH = dirs
        reply = hook._userdata_set(_Request({"files": {vsc: theme}}, host="localhost:7781"))
        assert reply == {"ok": True, "accepted": [vsc], "changed": 1}, reply
        listed = hook._userdata_get(None)
        assert listed["enabled"] is True and [f["path"] for f in listed["files"]] == [vsc]
        assert listed["files"][0]["from"] == "localhost:7781" and "text" not in listed["files"][0]
        for bad in ({"files": []}, {"nope": 1}, ValueError("no body")):
            code, body = hook._userdata_set(_Request(bad))
            assert code == 400, (bad, code, body)
        code, _ = hook._userdata_set(_Request({"files": {("/User/profiles/%x/settings.json" % i): "{}" for i in range(hook.USERDATA_MAX_FILES + 1)}}))
        assert code == 400

        # --- the injected document ----------------------------------------------------
        page = "<html><head><meta charset=utf-8></head><body></body></html>"
        nasty = '{ "a": "</script><script>alert(1)</script>", "b": "<!-- <script>", "c": "\u2028" }'
        html = hook._inject_userdata_seed(page, files={"/User/settings.json": nasty})
        body = _script_body(html)
        assert "<" not in body.split("var API")[0], "no '<' from a settings text may reach the script element"
        assert html.count("</script>") == 1 and html.count("<script") == 1, "the payload cannot close or open a script element"
        assert "\u2028" not in html
        assert hook._inject_userdata_seed(html, files={}) == html, "idempotent"
        assert hook._inject_userdata_seed("<html><body></body></html>", files={}) == "<html><body></body></html>"
        chained = hook._inject_new_window_profile(hook._inject_userdata_seed(page))
        assert chained.index('id="kirocrew-ide-userdata"') < chained.index('id="kirocrew-ide-new-window-profile"'), \
            "the settings seed runs before the script that reads the Default profile's settings"
        assert json.dumps(theme)[1:-1] in hook._inject_userdata_seed(page), "the route's record is what the document carries"

        hook._ctx.config = _Config({hook.USERDATA_KEY: "off"})
        assert hook._inject_userdata_seed(page) == page, "switched off: nothing injected"
        code, _ = hook._userdata_set(_Request({"files": {vsc: theme}}))
        assert code == 409
        hook._ctx.config = _Config()

        # --- the script, in a stand-in browser ----------------------------------------
        default_settings = '{ "window.newWindowProfile": "vsc" }'
        host = {"/User/settings.json": default_settings, vsc: theme}
        own = '{ "workbench.colorTheme": "Monokai" }'
        edited = '{ "workbench.colorTheme": "Solarized Dark" }'
        key = hook.USERDATA_SYNC_KEY
        cases = [
            {"name": "fresh origin", "host": host},
            {"name": "own copy wins", "host": host, "browser": {vsc: own, "/User/machineid": "m"}},
            {"name": "own copy still wins on later loads", "host": host, "browser": {vsc: own}, "loads": 3},
            {"name": "own copy edited later", "host": host, "browser": {vsc: edited},
             "ls": {key: json.dumps({vsc: "local:" + _fingerprint(own)})}},
            {"name": "host empty", "host": {}, "browser": {vsc: own, "/User/machineid": "m"}},
            {"name": "edited here", "host": host, "browser": {"/User/settings.json": default_settings, vsc: edited},
             "ls": {key: json.dumps({"/User/settings.json": _fingerprint(default_settings), vsc: _fingerprint(theme)})}},
            {"name": "unedited origin adopts", "host": host, "browser": {"/User/settings.json": default_settings, vsc: own},
             "ls": {key: json.dumps({"/User/settings.json": _fingerprint(default_settings), vsc: _fingerprint(own)})}},
            {"name": "edited here, host moved too", "host": host, "browser": {vsc: edited},
             "ls": {key: json.dumps({vsc: _fingerprint(own)})}},
            {"name": "removed here", "host": host, "browser": {"/User/settings.json": default_settings},
             "ls": {key: json.dumps({"/User/settings.json": _fingerprint(default_settings), vsc: _fingerprint(theme)})}},
            {"name": "live edit", "host": host, "thenEdit": {vsc: edited}},
            {"name": "nothing anywhere", "host": {}},
        ]
        work = os.path.join(tmp, "node")
        os.makedirs(work)
        results = {}
        for case in cases:
            script_file = os.path.join(work, "script.js")
            with open(script_file, "w", encoding="utf-8") as fh:
                fh.write(_script_body(hook._inject_userdata_seed(page, files=case["host"])))
            case_file = os.path.join(work, "case.json")
            with open(case_file, "w", encoding="utf-8") as fh:
                json.dump([dict(case, syncKey=key)], fh)
            runner = os.path.join(work, "runner.js")
            with open(runner, "w", encoding="utf-8") as fh:
                fh.write(RUNNER)
            proc = subprocess.run(["node", runner, script_file, case_file], capture_output=True, text=True, timeout=60)
            assert proc.returncode == 0, proc.stderr[-2000:]
            results[case["name"]] = json.loads(proc.stdout)[0]

        r = results["fresh origin"]
        assert r["files"] == host, r["files"]
        assert r["posts"] == [], "a seeded file is not reported back"
        assert r["synced"] == {"/User/settings.json": _fingerprint(default_settings), vsc: _fingerprint(theme)}, r["synced"]
        assert r["storeNames"] == ["vscode-userdata-store"] and r["dbVersion"] == 1, \
            "a first visit creates only the user-data store, below the workbench's own version"
        assert r["channel"] == ["vscode.indexedDB.vscode-userdata.changes"]

        # The regression the first browser run of the adoption rule caught: the first load left a
        # mark that the second load read as "reconciled", and replaced the browser's own copy.
        r = results["own copy still wins on later loads"]
        assert r["files"][vsc] == own, "a copy held before any reconcile survives every later load"
        assert r["posts"] == []

        r = results["own copy wins"]
        assert r["files"][vsc] == own, "a copy the browser holds is never overwritten"
        assert r["files"]["/User/settings.json"] == default_settings, "the file it lacks is seeded"
        assert r["posts"] == [], "first sight while the host holds a copy: nothing reported"
        assert r["synced"][vsc] == "local:" + _fingerprint(own), "a copy that never agreed with the host is not marked reconciled"

        r = results["own copy edited later"]
        assert len(r["posts"]) == 1 and r["posts"][0]["body"] == {"files": {vsc: edited}}, r["posts"]
        assert r["synced"][vsc] == _fingerprint(edited), "once reported and accepted it is reconciled"

        r = results["host empty"]
        assert len(r["posts"]) == 1 and r["posts"][0]["body"] == {"files": {vsc: own}}, r["posts"]
        assert r["posts"][0]["url"] == hook.USERDATA_API and r["posts"][0]["credentials"] == "same-origin"
        assert r["synced"] == {vsc: _fingerprint(own)}

        r = results["edited here"]
        assert len(r["posts"]) == 1 and r["posts"][0]["body"] == {"files": {vsc: edited}}, r["posts"]
        assert r["synced"][vsc] == _fingerprint(edited)

        r = results["unedited origin adopts"]
        assert r["posts"] == [], "an origin left behind with an older copy does not overwrite the record"
        assert r["files"][vsc] == theme, "a copy nobody edited here since its last reconcile takes the host's later edit"
        assert r["synced"][vsc] == _fingerprint(theme)

        r = results["edited here, host moved too"]
        assert r["files"][vsc] == edited, "a copy edited in this browser is never replaced"
        assert len(r["posts"]) == 1 and r["posts"][0]["body"] == {"files": {vsc: edited}}, r["posts"]

        r = results["removed here"]
        assert vsc not in r["files"], "a file removed in this browser is not brought back"
        assert r["posts"] == []

        r = results["live edit"]
        assert len(r["posts"]) == 1 and r["posts"][0]["body"] == {"files": {vsc: edited}}, r["posts"]

        r = results["nothing anywhere"]
        assert r["posts"] == [] and r["files"] == {} and r["synced"] is None
        print("userdata_seed_test: ok (%d script cases)" % len(cases))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
