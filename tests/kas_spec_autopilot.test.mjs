// node --test: a spec operation on Kiro's engine (runKasSpec) runs the session
// with the Autopilot pick the prepared tab showed while starting — sent to the
// hook as `config` BEFORE the invoke, so the hook's flag (the one that answers
// permissions) and KAS's own option agree with the toggle from the first turn.
// Until 0.38.6 the pick was never sent: KAS's default (`on`) lit the toggle while
// the hook's flag stayed off, and every shell command parked as an approval card.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { test } from "node:test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(import.meta.url);
const stub = {
  EventEmitter: class { constructor() { this.event = () => ({ dispose() {} }); } fire() {} },
  TreeItem: class { constructor(label, state) { this.label = label; this.collapsibleState = state; } },
  TreeItemCollapsibleState: { None: 0, Expanded: 2 },
  ThemeIcon: class { constructor(id) { this.id = id; } },
  FileType: { Directory: 2, File: 1 },
  Uri: { joinPath: (base, ...parts) => ({ path: [base.path, ...parts].join("/") }), parse: (s) => ({ toString: () => s }) },
  workspace: { getConfiguration: () => ({ get: (k) => (k === "checkpoints" ? false : undefined) }), workspaceFolders: [{ uri: { path: "/w" } }] },
  window: { setStatusBarMessage: () => undefined },
  commands: { executeCommand: async () => undefined },
  StatusBarAlignment: { Left: 1 }, ConfigurationTarget: { Global: 1 },
};
const Module = require("node:module");
const originalResolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  if (request === "vscode") return "vscode-stub";
  return originalResolve.call(this, request, ...rest);
};
require.cache["vscode-stub"] = { id: "vscode-stub", filename: "vscode-stub", loaded: true, exports: stub };
const ext = require(path.join(here, "..", "extension", "extension.js"));
const { ChatView } = ext.__test;

/** A Kas_Link stand-in: every request is recorded; the hook's replies are the minimum each op needs. */
function fakeLink(hookAutopilot) {
  const requests = [];
  return {
    requests,
    on: () => ({ dispose() {} }), dispose() {}, send() {},
    ready: async () => undefined,
    request: async (req) => {
      requests.push(req);
      if (req.op === "spec" && req.method === "_kiro/spec/resolveSession") return { result: { sessionId: "sess_1" } };
      if (req.op === "spec") return { result: {} };
      if (req.op === "attach") return { kind: "attached", sessionId: "sess_1", autopilot: hookAutopilot, running: false, lastSeq: 0 };
      if (req.op === "config") return { kind: "configured", sessionId: "sess_1", autopilot: req.autopilot, mode: "spec" };
      return {};
    },
  };
}

function chatWith(link) {
  const sessions = { projectPath: () => "/w", agents: [], onDidChange: () => ({ dispose() {} }), slot: () => null };
  const chat = new ChatView({ workspaceState: { get: () => undefined, update: () => {} }, subscriptions: [] }, sessions, { on: () => ({ dispose() {} }) });
  chat.post = () => undefined;
  chat.kas = link;
  return chat;
}

test("runKasSpec: the prepared tab's Autopilot pick is sent as config before the invoke", async () => {
  const link = fakeLink(false);
  const chat = chatWith(link);
  // The composer's pick is on; beginSpecRun's tab inherits it (as every new tab does).
  chat.lastSettings = { autopilot: true };
  const prepared = chat.beginSpecRun({ mode: "spec", kind: "spec", title: "spec foo: design", display: "Generate design" });
  assert.equal(prepared.settings.autopilot, true);
  const t = await chat.runKasSpec("generateDocument", { featureName: "foo", specDocuments: [], documentType: "design", action: "create" }, { feature: "foo", dir: { path: "/w/.kiro/specs/foo" }, title: "spec foo: design", tab: prepared });
  const ops = link.requests.map((r) => r.op + (r.method ? ":" + r.method.replace("_kiro/spec/", "") : ""));
  assert.deepEqual(ops, ["spec:resolveSession", "attach", "config", "spec:invoke"], "config lands between attach and the operation");
  const config = link.requests.find((r) => r.op === "config");
  assert.deepEqual({ sessionId: config.sessionId, autopilot: config.autopilot }, { sessionId: "sess_1", autopilot: true });
  assert.equal(t.kas.autopilot, true, "the tab's state is the hook's reply");
  assert.equal(t.settings.autopilot, true);
  assert.equal(t.key, "kas:sess_1");
});

test("runKasSpec: a pick of off is sent too — KAS's own default (on) must not win over the composer", async () => {
  const link = fakeLink(true);   // the hook already mirrors KAS's `on`
  const chat = chatWith(link);
  chat.lastSettings = { autopilot: false };
  const prepared = chat.beginSpecRun({ mode: "spec", kind: "spec", title: "spec foo: tasks", display: "Generate tasks" });
  const t = await chat.runKasSpec("generateDocument", { featureName: "foo", specDocuments: [], documentType: "tasks", action: "create" }, { feature: "foo", dir: { path: "/w/.kiro/specs/foo" }, title: "spec foo: tasks", tab: prepared });
  const config = link.requests.find((r) => r.op === "config");
  assert.equal(config.autopilot, false);
  assert.equal(t.kas.autopilot, false);
});

test("runKasSpec: without a prepared tab there is no pick to apply — the session keeps KAS's own setting", async () => {
  const link = fakeLink(true);
  const chat = chatWith(link);
  await chat.runKasSpec("analyzeRequirements", { featureName: "foo", specDocuments: [] }, { feature: "foo", dir: { path: "/w/.kiro/specs/foo" }, title: "Analyze requirements: foo" });
  assert.equal(link.requests.filter((r) => r.op === "config").length, 0);
  assert.deepEqual(link.requests.map((r) => r.op), ["spec", "attach", "spec"]);
});
