// node --test: Kiro's "You can now:" links. The Spec agent in kiro-cli ends a
// requirements / design / bugfix phase with a list of next steps on its own
// kiro-spec:// protocol (create?featureName&documentType, spec?featureName&action);
// Kiro's IDE renders them as clickable purple text. Here the renderer draws them as
// buttons, a click posts `specAction`, and the link runs the Specs view's own
// command on the named spec. The gateway's phase prompts ask for the same closing,
// so the buttons appear on either engine.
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
  Uri: { joinPath: (base, ...parts) => ({ path: [base.path, ...parts].join("/").replace(/\/{2,}/g, "/") }), parse: (s) => ({ toString: () => s }), file: (p) => ({ path: p }) },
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
const { parseSpecActionLink, specActionCommand, specForActionLink, runSpecActionLink, writeSpecPhase, specNextLinks, phasePrompt, mdToHtml, chatHtml } = ext.__test;

// The exact shapes the Spec agent's system prompt (kiro-cli 3.7.1) tells it to emit, and the
// ones seen in 300+ sessions on this desk.
test("parseSpecActionLink: Kiro's create and spec links, nothing else", () => {
  assert.deepEqual(parseSpecActionLink("kiro-spec://create?featureName=v2-agent-first&documentType=design"), { op: "create", feature: "v2-agent-first", documentType: "design" });
  assert.deepEqual(parseSpecActionLink("kiro-spec://create?featureName=foo&documentType=tasks"), { op: "create", feature: "foo", documentType: "tasks" });
  assert.deepEqual(parseSpecActionLink("kiro-spec://create?featureName=foo&documentType=requirements"), { op: "create", feature: "foo", documentType: "requirements" });
  assert.deepEqual(parseSpecActionLink("kiro-spec://create?featureName=foo&documentType=bugfix"), { op: "create", feature: "foo", documentType: "bugfix" });
  assert.deepEqual(parseSpecActionLink("kiro-spec://create?featureName=foo&documentType=Design.md"), { op: "create", feature: "foo", documentType: "design" }, "case and a .md suffix tolerated");
  assert.deepEqual(parseSpecActionLink("kiro-spec://spec?featureName=foo&action=analyze"), { op: "spec", feature: "foo", action: "analyze" });
  assert.deepEqual(parseSpecActionLink("kiro-spec://spec?featureName=foo&action=runTasks"), { op: "spec", feature: "foo", action: "runTasks", makeAllRequired: false });
  assert.deepEqual(parseSpecActionLink("kiro-spec://spec?featureName=foo&action=runTasks&makeAllRequired=true"), { op: "spec", feature: "foo", action: "runTasks", makeAllRequired: true });
  assert.deepEqual(parseSpecActionLink("KIRO-SPEC://Spec?action=analyze&featureName=foo#x"), { op: "spec", feature: "foo", action: "analyze" }, "scheme case, parameter order and a fragment do not matter");
  // Not Kiro's: the template placeholders the prompt itself contains, unknown documents or actions, no feature, other schemes.
  for (const bad of [
    "kiro-spec://create?featureName=FEATURE-NAME&documentType=DOCUMENT-TYPE",
    "kiro-spec://spec?featureName=foo&action=ACTION",
    "kiro-spec://create?documentType=design",
    "kiro-spec://spec?featureName=foo",
    "kiro-spec://spec?featureName=foo&action=deleteEverything",
    "kiro-spec://open?featureName=foo",
    "https://example.com/kiro-spec://create?featureName=foo&documentType=design",
    "file:///w/.kiro/specs/foo/design.md", "", null, undefined,
  ]) assert.equal(parseSpecActionLink(bad), null, String(bad));
});

test("specActionCommand: each link is one of the Specs view's own commands", () => {
  const cmd = (url) => specActionCommand(parseSpecActionLink(url));
  assert.equal(cmd("kiro-spec://create?featureName=foo&documentType=design"), "kirocrew.spec.design");
  assert.equal(cmd("kiro-spec://create?featureName=foo&documentType=tasks"), "kirocrew.spec.tasks");
  assert.equal(cmd("kiro-spec://create?featureName=foo&documentType=requirements"), "kirocrew.spec.requirements");
  assert.equal(cmd("kiro-spec://create?featureName=foo&documentType=bugfix"), "kirocrew.spec.bugfix");
  assert.equal(cmd("kiro-spec://spec?featureName=foo&action=analyze"), "kirocrew.spec.analyze");
  assert.equal(cmd("kiro-spec://spec?featureName=foo&action=runTasks"), "kirocrew.spec.runAll");
  assert.equal(cmd("kiro-spec://spec?featureName=foo&action=runTasks&makeAllRequired=true"), "kirocrew.spec.runAllOptional");
  assert.equal(specActionCommand(null), null);
});

test("specForActionLink: the named spec, the one under the preferred root when two folders share the name", () => {
  const a = { name: "foo", dir: { path: "/a/.kiro/specs/foo" } }, b = { name: "foo", dir: { path: "/b/.kiro/specs/foo" } }, c = { name: "bar", dir: { path: "/a/.kiro/specs/bar" } };
  assert.equal(specForActionLink([a, b, c], "foo", "/b"), b);
  assert.equal(specForActionLink([a, b, c], "foo", "/b/"), b);
  assert.equal(specForActionLink([a, b, c], "foo", "/a"), a);
  assert.equal(specForActionLink([a, b, c], "foo", ""), a, "no preference: the first");
  assert.equal(specForActionLink([a, b, c], "foo", "/elsewhere"), a, "a root that holds neither: the first");
  assert.equal(specForActionLink([a, b, c], "nope", "/a"), null);
  assert.equal(specForActionLink([], "foo", "/a"), null);
});

test("runSpecActionLink: runs the command on the spec with offered: true; warns on a foreign link or an unknown spec", async () => {
  const warnings = [], runs = [];
  stub.window.showWarningMessage = async (m) => { warnings.push(m); };
  stub.commands.executeCommand = async (cmd, node) => { runs.push({ cmd, node }); };
  stub.workspace.workspaceFolders = [{ uri: { path: "/w" }, name: "w" }];
  stub.workspace.fs = {
    readDirectory: async (uri) => (uri.path === "/w/.kiro/specs" ? [["foo", 2]] : []),
    readFile: async (uri) => { if (uri.path === "/w/.kiro/specs/foo/requirements.md") return new TextEncoder().encode("# R\n"); throw new Error("ENOENT " + uri.path); },
  };
  try {
    const out = await runSpecActionLink("kiro-spec://create?featureName=foo&documentType=design", { preferRoot: "/w" });
    assert.equal(out.command, "kirocrew.spec.design");
    assert.equal(out.spec.name, "foo");
    assert.equal(runs.length, 1);
    assert.equal(runs[0].cmd, "kirocrew.spec.design");
    assert.equal(runs[0].node.spec.name, "foo");
    assert.equal(runs[0].node.contextValue, "spec");
    assert.equal(runs[0].node.offered, true, "the agent proposed the step: the phase guard is skipped");
    await runSpecActionLink("kiro-spec://spec?featureName=foo&action=runTasks&makeAllRequired=true", {});
    assert.equal(runs[1].cmd, "kirocrew.spec.runAllOptional");
    // A create link for a document that exists OPENS it (Kiro's IDE: create on a populated target
    // just opens it); no "Update the requirements" session the user never asked for.
    const opened = [];
    stub.workspace.fs.stat = async (uri) => { opened.push(uri.path); return { type: 1 }; };
    stub.workspace.openTextDocument = async (uri) => ({ uri, lineCount: 1 });
    stub.window.showTextDocument = async () => ({});
    const out2 = await runSpecActionLink("kiro-spec://create?featureName=foo&documentType=requirements", { preferRoot: "/w" });
    assert.deepEqual({ command: out2.command, path: out2.path }, { command: "open", path: "/w/.kiro/specs/foo/requirements.md" });
    assert.deepEqual(opened, ["/w/.kiro/specs/foo/requirements.md"]);
    assert.equal(runs.length, 2, "no spec command ran");
    assert.equal(await runSpecActionLink("kiro-spec://create?featureName=nope&documentType=design", { preferRoot: "/w" }), null);
    assert.match(warnings[0], /spec `nope` is not in this workspace/);
    assert.equal(await runSpecActionLink("https://example.com/", {}), null);
    assert.match(warnings[1], /not a spec action link/);
    assert.equal(runs.length, 2);
  } finally {
    stub.workspace.workspaceFolders = []; delete stub.workspace.fs; delete stub.commands.executeCommand; delete stub.window.showWarningMessage;
    delete stub.workspace.openTextDocument; delete stub.window.showTextDocument;
  }
});

test("mdToHtml: a kiro-spec:// link whose label is a document's file name is the file's link, not a button", () => {
  // "Created [tasks.md](kiro-spec://create?…&documentType=tasks)" — the agent naming what it wrote.
  const html = mdToHtml("Created [tasks.md](kiro-spec://create?featureName=v2-agent-first&documentType=tasks). The format check found no issues, and `.config.kiro` is unchanged.");
  assert.match(html, /<a class="path" data-path="\.kiro\/specs\/v2-agent-first\/tasks\.md" title="Open \.kiro\/specs\/v2-agent-first\/tasks\.md">tasks\.md<\/a>/);
  assert.doesNotMatch(html, /spec-action/);
  // The path is the link's document, the label only the text; case, a path prefix and a URL-encoded name are tolerated.
  assert.match(mdToHtml("[Design.md](kiro-spec://create?featureName=foo&documentType=design)"), /data-path="\.kiro\/specs\/foo\/design\.md"[^>]*>Design\.md</);
  assert.match(mdToHtml("[.kiro/specs/foo/bugfix.md](kiro-spec://create?featureName=foo&documentType=bugfix)"), /data-path="\.kiro\/specs\/foo\/bugfix\.md"/);
  assert.match(mdToHtml("[requirements.md](kiro-spec://create?featureName=my%20spec&documentType=requirements)"), /data-path="\.kiro\/specs\/my spec\/requirements\.md"/);
  // An action label stays a button, even for the same URL; a spec?action link is never a file.
  assert.match(mdToHtml("[Generate Task List](kiro-spec://create?featureName=foo&documentType=tasks)"), /class="spec-action"/);
  assert.match(mdToHtml("[tasks.md](kiro-spec://spec?featureName=foo&action=runTasks)"), /class="spec-action"/);
  // A file-name label on a link with no usable document falls back to the button (the host then warns).
  assert.match(mdToHtml("[tasks.md](kiro-spec://create?featureName=foo&documentType=DOCUMENT-TYPE)"), /class="spec-action"/);
});

test("writeSpecPhase force: an offered step skips the predecessor guard (Generate Task List right after the requirements)", async () => {
  const warnings = [], turns = [];
  stub.window.showWarningMessage = async (m) => { warnings.push(m); };
  const chat = { specEngine: async () => "kas", sendSpecTurn: async (f, kind, file, opts) => { turns.push({ f, kind, file, opts }); return { key: "kas:s", reused: false }; } };
  const spec = { name: "foo", dir: { path: "/w/.kiro/specs/foo" }, present: { "requirements.md": true }, config: { specId: "x", workflowType: "requirements-first", specType: "feature" } };
  try {
    assert.equal(await writeSpecPhase("tasks", spec, chat), null, "from the Specs view the guard holds");
    assert.deepEqual(warnings, ["Write design first — tasks is derived from it."]);
    const out = await writeSpecPhase("tasks", spec, chat, { force: true });
    assert.deepEqual(out, { key: "kas:s", reused: false });
    assert.deepEqual(turns, [{ f: "foo", kind: "generate", file: "tasks.md", opts: { dir: { path: "/w/.kiro/specs/foo" } } }]);
    assert.equal(warnings.length, 1);
    assert.equal(await writeSpecPhase("notes", spec, chat, { force: true }), null, "force never makes a non-document a document");
  } finally { delete stub.window.showWarningMessage; }
});

test("specNextLinks / phasePrompt: the gateway prompts close with Kiro's own table of links per workflow and phase", () => {
  const spec = (config) => ({ name: "foo", workspace: { uri: { path: "/w" } }, present: { "requirements.md": true }, config: Object.assign({ specId: "x", workflowType: "requirements-first", specType: "feature" }, config || {}) });
  const design = "- [Generate Tech Design](kiro-spec://create?featureName=foo&documentType=design)";
  const tasks = "- [Generate Task List](kiro-spec://create?featureName=foo&documentType=tasks)";
  const requirements = "- [Generate Requirements](kiro-spec://create?featureName=foo&documentType=requirements)";
  const analyze = "- [Analyze Requirements](kiro-spec://spec?featureName=foo&action=analyze)";
  const list = (s) => s.split("`You can now:`")[1].split("\n").filter((l) => l.startsWith("- "));
  // requirements-first
  assert.deepEqual(list(specNextLinks("requirements", spec())), [design, tasks, analyze]);
  assert.deepEqual(list(specNextLinks("design", spec())), [tasks]);
  assert.match(specNextLinks("tasks", spec()), /do not offer navigation links; tell the user: "The spec is ready for implementation!/);
  // design-first
  assert.deepEqual(list(specNextLinks("design", spec({ workflowType: "design-first" }))), [tasks, requirements]);
  assert.deepEqual(list(specNextLinks("requirements", spec({ workflowType: "design-first" }))), [tasks, analyze]);
  // bugfix (whatever its workflow type)
  assert.deepEqual(list(specNextLinks("bugfix", spec({ specType: "bugfix", workflowType: "design-first" }))), [design, tasks]);
  assert.deepEqual(list(specNextLinks("design", spec({ specType: "bugfix" }))), [tasks]);
  assert.equal(specNextLinks("requirements", spec({ specType: "bugfix" })), "", "a bugfix spec has no requirements phase to close");
  assert.equal(specNextLinks("design", { name: "" }), "");
  // The phase prompts carry them.
  assert.match(phasePrompt("requirements", spec(), "idea"), /You can now:`[\s\S]*Generate Tech Design[\s\S]*Generate Task List[\s\S]*Analyze Requirements/);
  assert.match(phasePrompt("design", spec()), /You can now:`[^\n]*\n- \[Generate Task List\]\(kiro-spec:\/\/create\?featureName=foo&documentType=tasks\)$/);
  assert.match(phasePrompt("bugfix", spec({ specType: "bugfix" }), "bug"), /Generate Tech Design[\s\S]*Generate Task List/);
  assert.doesNotMatch(phasePrompt("bugfix", spec({ specType: "bugfix" }), "bug"), /Analyze Requirements/);
  assert.match(phasePrompt("tasks", spec()), /ready for implementation!/);
  assert.doesNotMatch(phasePrompt("tasks", spec()), /kiro-spec:\/\//);
  // "Generate Task List" straight after the requirements: the tasks prompt no longer sends the agent to read a design that is not there.
  assert.match(phasePrompt("tasks", spec()), /there is no \.kiro\/specs\/foo\/design\.md yet/);
  assert.doesNotMatch(phasePrompt("tasks", spec()), /Read \.kiro\/specs\/foo\/requirements\.md and \.kiro\/specs\/foo\/design\.md/);
  const withDesign = spec(); withDesign.present["design.md"] = true;
  assert.match(phasePrompt("tasks", withDesign), /Read \.kiro\/specs\/foo\/requirements\.md and \.kiro\/specs\/foo\/design\.md and write/);
});

test("mdToHtml: a kiro-spec:// link is a button, never an external link or a path", () => {
  const html = mdToHtml("You can now:\n- [Generate Tech Design](kiro-spec://create?featureName=foo&documentType=design)\n- [Analyze Requirements](kiro-spec://spec?featureName=foo&action=analyze)\n\nSee [the docs](https://kiro.dev/docs) and `design.md`.");
  assert.match(html, /<li><a class="spec-action" role="button" data-spec-action="kiro-spec:\/\/create\?featureName=foo&amp;documentType=design" title="[^"]*">Generate Tech Design<\/a>\s*<\/li>/);
  assert.match(html, /data-spec-action="kiro-spec:\/\/spec\?featureName=foo&amp;action=analyze"[^>]*>Analyze Requirements<\/a>/);
  assert.equal((html.match(/class="spec-action"/g) || []).length, 2);
  assert.doesNotMatch(html, /data-url="kiro-spec/);
  assert.doesNotMatch(html, /data-path="kiro-spec/);
  assert.match(html, /<a class="link" data-url="https:\/\/kiro.dev\/docs"/, "ordinary links are untouched");
  // The chat page wires the button and styles it; the spec editor page wires it too.
  const page = chatHtml("fox.svg");
  assert.match(page, /a\.spec-action\{/);
  assert.match(page, /a\.spec-action, button\.copy/);
  assert.match(page, /type:'specAction'/);
});
