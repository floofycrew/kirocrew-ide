// node --test: the spec phase commands (Write requirements / bugfix / design / tasks —
// the Specs view's Write rows, the spec-row menu, the spec editor's → Continue) are
// spec turns through sendSpecTurn, so they run on the engine specEngine() picks
// (Kiro's own, in kiro-cli, when it is usable) and never straight on the gateway.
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
  workspace: { getConfiguration: () => ({ get: () => undefined }), workspaceFolders: [] },
  window: {}, commands: {}, StatusBarAlignment: { Left: 1 }, ConfigurationTarget: { Global: 1 },
};
const Module = require("node:module");
const originalResolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  if (request === "vscode") return "vscode-stub";
  return originalResolve.call(this, request, ...rest);
};
require.cache["vscode-stub"] = { id: "vscode-stub", filename: "vscode-stub", loaded: true, exports: stub };
const ext = require(path.join(here, "..", "extension", "extension.js"));
const { specPhaseTurn, specPhaseIdeaPrompt, writeSpecPhase } = ext.__test;

const spec = (present, config) => ({ name: "foo", dir: { path: "/w/.kiro/specs/foo" }, present, config: Object.assign({ specId: "x", workflowType: "requirements-first", specType: "feature" }, config || {}) });

test("specPhaseTurn: generate a missing document, update an existing one, in the spec's own order", () => {
  // requirements-first: requirements → design → tasks.
  assert.deepEqual(specPhaseTurn("requirements", spec({})), { kind: "generate", file: "requirements.md", blocked: null });
  assert.deepEqual(specPhaseTurn("design", spec({})), { kind: "generate", file: "design.md", blocked: "requirements.md" }, "a design is derived from the requirements");
  assert.deepEqual(specPhaseTurn("design", spec({ "requirements.md": true })), { kind: "generate", file: "design.md", blocked: null });
  assert.deepEqual(specPhaseTurn("tasks", spec({ "requirements.md": true })), { kind: "generate", file: "tasks.md", blocked: "design.md" }, "tasks are derived from the design");
  assert.deepEqual(specPhaseTurn("tasks", spec({ "design.md": true })), { kind: "generate", file: "tasks.md", blocked: "requirements.md" });
  assert.deepEqual(specPhaseTurn("design.md", spec({ "requirements.md": true, "design.md": true })), { kind: "update", file: "design.md", blocked: null }, "an existing document is updated (Kiro's generateDocument action: update); a .md suffix is accepted");
  // design-first writes its design first — the old guard refused this with "Write requirements first".
  assert.deepEqual(specPhaseTurn("design", spec({}, { workflowType: "design-first" })), { kind: "generate", file: "design.md", blocked: null });
  assert.deepEqual(specPhaseTurn("requirements", spec({}, { workflowType: "design-first" })), { kind: "generate", file: "requirements.md", blocked: "design.md" });
  // fast-task leads with tasks.
  assert.deepEqual(specPhaseTurn("tasks", spec({}, { workflowType: "fast-task" })), { kind: "generate", file: "tasks.md", blocked: null });
  // a bugfix spec: bugfix → design → tasks, whatever its workflow type; requirements is not one of its documents.
  assert.deepEqual(specPhaseTurn("bugfix", spec({}, { specType: "bugfix" })), { kind: "generate", file: "bugfix.md", blocked: null });
  assert.deepEqual(specPhaseTurn("design", spec({}, { specType: "bugfix" })), { kind: "generate", file: "design.md", blocked: "bugfix.md" });
  assert.equal(specPhaseTurn("requirements", spec({}, { specType: "bugfix" })), null);
  assert.equal(specPhaseTurn("bugfix", spec({})), null, "a feature spec has no bugfix document");
  assert.equal(specPhaseTurn("notes", spec({})), null);
  assert.equal(specPhaseIdeaPrompt("bugfix.md"), "What is the bug? (what happens, what should happen)");
  assert.equal(specPhaseIdeaPrompt("requirements.md"), "What should this feature do?");
});

function fakeChat(engine) {
  const calls = { turns: [], engineAsked: 0 };
  return {
    calls,
    specEngine: async () => { calls.engineAsked++; return engine; },
    sendSpecTurn: async (feature, kind, file, opts) => { calls.turns.push({ feature, kind, file, opts }); return { key: engine === "kas" ? "kas:s1" : "k1", reused: false }; },
  };
}

test("writeSpecPhase: Write design goes through sendSpecTurn — Kiro's engine when it is usable — never straight to the gateway", async () => {
  const warnings = [];
  stub.window.showWarningMessage = async (m) => { warnings.push(m); };
  stub.window.showInputBox = async () => { throw new Error("no question for a design"); };
  const chat = fakeChat("kas");
  const out = await writeSpecPhase("design", spec({ "requirements.md": true }), chat);
  assert.deepEqual(out, { key: "kas:s1", reused: false });
  assert.deepEqual(chat.calls.turns, [{ feature: "foo", kind: "generate", file: "design.md", opts: { dir: { path: "/w/.kiro/specs/foo" } } }], "the spec turn Next document sends: sendSpecTurn picks the engine (generateDocument on kiro-cli)");
  assert.equal(chat.calls.engineAsked, 0, "no idea to ask for a design, so the engine is not probed here");
  assert.deepEqual(warnings, []);
  // An existing design is an update (the spec editor's Continue does not reach this: it offers Open design then).
  await writeSpecPhase("design", spec({ "requirements.md": true, "design.md": true }), chat);
  assert.equal(chat.calls.turns[1].kind, "update");
  // Tasks the same way.
  await writeSpecPhase("tasks", spec({ "requirements.md": true, "design.md": true }), chat);
  assert.deepEqual([chat.calls.turns[2].kind, chat.calls.turns[2].file], ["generate", "tasks.md"]);
});

test("writeSpecPhase: a document whose predecessor is missing is refused with the one to write first", async () => {
  const warnings = [];
  stub.window.showWarningMessage = async (m) => { warnings.push(m); };
  const chat = fakeChat("kas");
  assert.equal(await writeSpecPhase("design", spec({}), chat), null);
  assert.equal(await writeSpecPhase("tasks", spec({ "requirements.md": true }), chat), null);
  assert.equal(await writeSpecPhase("design", spec({}, { specType: "bugfix" }), chat), null);
  assert.equal(await writeSpecPhase("requirements", spec({}, { specType: "bugfix" }), chat), null, "not a document of a bugfix spec");
  assert.deepEqual(warnings, [
    "Write requirements first — design is derived from it.",
    "Write design first — tasks is derived from it.",
    "Write bugfix first — design is derived from it.",
    "requirements is not a document of the spec foo.",
  ]);
  assert.deepEqual(chat.calls.turns, [], "nothing sent");
});

test("writeSpecPhase: the leading document asks for the idea on the gateway only; Kiro's engine asks in the chat itself", async () => {
  const asked = [];
  stub.window.showWarningMessage = async () => {};
  let answer = "Add dark mode";
  stub.window.showInputBox = async (o) => { asked.push(o.prompt); return answer; };
  // Gateway: the idea seeds the mod's requirements prompt (phasePrompt's `extra`).
  const gateway = fakeChat("gateway");
  await writeSpecPhase("requirements", spec({}), gateway);
  assert.deepEqual(asked, ["What should this feature do?"]);
  assert.deepEqual(gateway.calls.turns[0], { feature: "foo", kind: "generate", file: "requirements.md", opts: { dir: { path: "/w/.kiro/specs/foo" }, idea: "Add dark mode" } });
  await writeSpecPhase("bugfix", spec({}, { specType: "bugfix" }), gateway);
  assert.equal(asked[1], "What is the bug? (what happens, what should happen)");
  // Esc on the question sends nothing.
  answer = undefined;
  assert.equal(await writeSpecPhase("requirements", spec({}), gateway), null);
  assert.equal(asked.length, 3);
  assert.equal(gateway.calls.turns.length, 2);
  // An existing requirements document is an update: no question.
  answer = "unused";
  await writeSpecPhase("requirements", spec({ "requirements.md": true }), gateway);
  assert.equal(asked.length, 3);
  assert.equal(gateway.calls.turns[2].kind, "update");
  // Kiro's engine: generateDocument has no idea field (Kiro's own prompt is "Create the requirements for <feature>"), so no box.
  const kas = fakeChat("kas");
  await writeSpecPhase("requirements", spec({}), kas);
  assert.equal(asked.length, 3, "no input box on Kiro's engine");
  assert.deepEqual(kas.calls.turns[0], { feature: "foo", kind: "generate", file: "requirements.md", opts: { dir: { path: "/w/.kiro/specs/foo" } } });
  assert.equal(kas.calls.engineAsked, 1);
});
