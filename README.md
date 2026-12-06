# KiroCrew IDE

A full VS Code workbench inside your
[KiroCrew](https://github.com/kirodotdev/KiroCrew) dashboard — with KiroCrew
chat, durable sessions and the Kiro spec workflow in the editor. One port, no
extra tunnel.

[Report a bug](https://github.com/floofycrew/kirocrew-ide/issues/new?labels=bug)
· [Request a feature](https://github.com/floofycrew/kirocrew-ide/issues/new?labels=enhancement)
· [Latest release](https://github.com/floofycrew/kirocrew-ide/releases/latest)
· [MIT licence](https://github.com/floofycrew/kirocrew-ide/blob/main/LICENSE)
· [FloofyCrew, the mod manager](https://github.com/floofycrew/FloofyCrew)

![Opening a folder in the KiroCrew IDE, chatting with a crew agent in the editor and running a spec](.github/shots/kirocrew-ide-demo.gif)

## What is it?

KiroCrew IDE is a [FloofyCrew](https://github.com/floofycrew/FloofyCrew) mod
that turns KiroCrew into your IDE. It runs a VS Code web engine
(openvscode-server) next to the KiroCrew gateway, serves the workbench **inside
the dashboard on the dashboard's own port**, and puts KiroCrew into the
workbench: chat with any crew agent, sessions that survive a dropped ssh
connection, tool approvals from the editor, and the Kiro spec workflow
(requirements → design → tasks → **Run all tasks**) over
`.kiro/specs`.

Unofficial. Not affiliated with Kiro or the KiroCrew maintainers.

## Install

**1. Install FloofyCrew** on the host that runs your KiroCrew gateway (skip if
`floofy doctor` already works there):

```bash
curl -fsSL https://raw.githubusercontent.com/floofycrew/FloofyCrew/main/packaging/public/install.sh | sh
floofy doctor
```

The installer ends in `floofy init`, which shows a one-time warning and installs
nothing until you agree. Other install paths (a wheel into the host's own
virtualenv, the internal edition) are in the
[FloofyCrew README](https://github.com/floofycrew/FloofyCrew#install).

**2. Install the mod** and restart the gateway once (the same-origin route is
added while the gateway composes its router; the FloofyCrew page has a restart
button):

```bash
floofy install kirocrew-ide
kirocrew restart
```

or click *Install* on the dashboard's **FloofyCrew** page.

**3. Open it.** In the dashboard sidebar: **Apps → KiroCrew IDE**, pick a
folder, press **Start**. The first start offers to download the engine
(openvscode-server, MIT, ~100 MB) after your confirmation; an
`openvscode-server` or `code-server` already on PATH is used instead.

That is the whole onboarding. Everything else below is optional reading.

[Back to top](#kirocrew-ide)

---

## A tour

**The App page** is where a workspace starts: a folder picker with recent
workspaces, Start/Stop, engine install, and the workbench docked right there
while the engine runs. **Fullscreen** raises it over the whole dashboard.

![The KiroCrew IDE App page before a workspace is opened](.github/shots/kirocrew-ide-app.png)

**The workbench** is VS Code with KiroCrew in the secondary side bar: one
session per chat tab, every installed agent in the picker, approvals inline,
file paths as links into editor tabs. It follows the dashboard's light or dark
mode until you pick a theme of your own.

![The KiroCrew IDE: a VS Code workbench docked in the KiroCrew dashboard, with KiroCrew chat in the side bar](.github/shots/kirocrew-ide.png)

## What you get

- **One port.** The workbench is served same-origin at `/kirocrew-ide`; the port
  you already forward carries the IDE. Nothing extra to tunnel.
- **KiroCrew chat in the editor.** Tabs, per-project history, any installed
  agent, streaming answers, approvals and question cards inline, images, and a
  `#` picker for files, open editors, steering, problems, the terminal, the git
  diff, a folder or a spec. Sessions run in the gateway, so closing the laptop
  loses nothing.
- **Specs like Kiro.** A *Specs* view over `.kiro/specs`, **Run all tasks** on a
  `tasks.md` (one durable session, every task back to back), a run that
  resumes itself when a turn is cut, code lenses per task state, a spec editor
  with review comments, and a completeness donut per workspace. Every spec
  action opens a chat of its own, and that chat says it is starting the moment
  you click, not when the session is ready. A spec file opens as markdown text
  (so a diff shows the source); *Review* in the Specs view, the editor's
  preview action and Ctrl/Cmd+K V open the spec editor. The agent's own
  "You can now:" next steps (**Generate Tech Design**, **Generate Task List**,
  **Analyze Requirements**, …) are buttons in the transcript, as in Kiro's IDE;
  a click runs that spec action, or opens the document when it is already
  written. A document the agent merely *names* with the same link
  ("Created [tasks.md](…)") is the file's own link, like every other path.
- **An empty chat offers the four workflows.** Spec, Quick Spec, Bug Fix and
  Plan as tiles — and as the picker's single *Workflows* group. Each runs
  Kiro's own mode in kiro-cli when it is available and the mod's prompt frame
  otherwise; you pick the workflow, never the engine.
- **Workflows like Kiro.** Steering, Skills and Agent Hooks views with
  generate / refine / import, the editor's *KiroCrew* right-click menu, *Ask the
  agent to fix* on any diagnostic, a commit message from the staged diff.
- **Revert changes, like Kiro.** Every chat turn starts with a workspace
  checkpoint; hover a message for **↶ Revert changes** to put the files back to
  how they were before it (edits undone, files created since removed), with
  Undo in the chat. Checkpoints are git trees written through a temporary
  index, so your own index, HEAD, branches and stash are never touched; they
  sit under `refs/kirocrew/checkpoints/` and are pruned to 200 per repository.
  *KiroCrew: Revert workspace to a checkpoint…* in the palette lists them all.
  Folders that are not git repositories get no checkpoints (the chat says so
  once). `kirocrew.checkpoints: false` turns it off.
- **A throttled turn sends itself again.** When the model provider refuses a
  turn for rate ("Bedrock is throttling requests…"), the chat waits — 4 s, then
  12 s, 30 s, a minute — and sends the same turn again, up to
  `kirocrew.throttleRetries` times (3; 0 turns it off), on gateway chats and
  Kiro-mode sessions alike. The pane keeps working through the wait and names
  the retry, Stop or a new message cancels it, and when the retries run out the
  transcript says so. A spent usage limit and a model that is unavailable on the
  backend are never retried: waiting does not help either one.
- **Several workspaces, one engine.** A tab row like a browser's; idle
  workspaces sleep and wake in seconds. Profiles follow you between browsers,
  and since 0.38.13 so do each profile's settings, colour theme and
  keybindings, also when a tunnel moves the dashboard to another port (the
  first load under a new port shows the stock colours for about two seconds).
- **Extensions from both stores.** The Extensions view searches Open VSX and
  the Microsoft Marketplace together.

The detailed description of every feature, with the edge cases and the bugs
each release fixed, is in [docs/reference.md](docs/reference.md).

## Two engines

The picker has one **Workflows** group — Spec, Quick Spec, Bug Fix, Plan — and
one *Your agents* group. Picking a workflow is picking the workflow, never the
engine behind it: each runs **Kiro's own mode in kiro-cli** when a logged-in
`kiro-cli` is usable on the gateway host, and the mod's prompt frame on your
agent when it is not (the row says so). The spec actions follow the same rule:
`kirocrew.specEngine` ships as `kas`, so Create spec, Sync / Next, Start task,
Run all and Analyze requirements run Kiro's real Spec engine, falling back to
the gateway path when kiro-cli is unavailable or lacks a spec method.
`kirocrew.specEngine: gateway` keeps every spec action on the mod's prompts.
The phase commands — Write requirements / bugfix / design / tasks on a spec row
or the Specs view's missing-document rows, and the spec editor's → Continue
(**Write design**, **Write task list**) — are spec turns like Next document
since 0.38.5: `generateDocument` (action create, or update when the document
exists) on Kiro's engine, the mod's phase prompt with the sibling documents as
`#file` context on the gateway. Until then they went straight to the gateway,
so **Write design** opened a gateway session on the default agent while every
other spec action ran in kiro-cli. Their guard follows the spec's document
order: a design needs its requirements (or bugfix report) first, tasks the
design, a design-first spec writes the design first (the old guard refused it).
The leading document, when missing and bound for the gateway, asks for the
feature idea first; on Kiro's engine the agent asks in the chat, as Kiro's IDE
does.

- **Kiro modes (kiro-cli)**: Kiro's real Spec, Quick Spec, Bug Fix and Plan
  engines, run in a `kiro-cli acp --agent-engine v3` child that the mod's hook
  owns on the gateway host, one per open workspace (a folder the IDE has
  open, or a root of an open `.code-workspace`; a window opened on a workspace
  file whose root is not itself in the IDE's list still gets its engine, the
  file travelling with the request, since 0.38.4), spoken to over the Agent
  Client Protocol. The tab's transcript, approval cards, question cards, Stop
  and the model / effort / Autopilot picks all work, but **KAS's own
  permissions and Autopilot apply, not KiroCrew's**, and steering is loaded by
  Kiro itself. The tab's **Autopilot** toggle means "no approval cards": on,
  the hook answers every permission KAS asks with its first allow option
  (Kiro's own Autopilot writes files without asking but still asks for shell
  commands); the hook's flag follows KAS's own `autopilot` option, so a
  session whose option reads *on* (kiro-cli's default) is answered too. Until
  0.38.6 only the hook's own `configure` set that flag: a session resolved for
  Generate design showed Autopilot on while every `cd …` still parked as a
  card, cleared only by toggling off and on. A spec operation also runs with
  the Autopilot pick its tab showed while starting (the composer's, sent to
  the session before the operation), as on the gateway path. Sessions live in
  kiro-cli's store (`~/.kiro/sessions`); close
  the laptop mid-turn and the turn keeps running; a reload replays what you
  missed. History lists them under *Kiro modes*; the mod's FloofyCrew page has
  a read-only table of them. Needs `kiro-cli login` on the gateway host;
  *KiroCrew: Which engine runs the workflows?* says what is missing.
- **Gateway sessions** (*Your agents*, and the Workflows fallback): a KiroCrew
  session like the dashboard's, with your crew agents, KiroCrew's policy,
  approvals, memory and steering injection. The Spec / Quick Spec / Bug Fix /
  Plan frames here are the mod's own prompts on your agent.

Why the gateway cannot run the built-in modes itself: KiroCrew rewrites
Kiro's bundled agent ids (`spec`, `plan`, …) to `<id>-crewmate` and refuses an
id the engine advertises as its own, so no gateway session can be one of
them. The hook's direct child is the one place they run.

[Back to top](#kirocrew-ide)

---

## Configuration

Mod config (the mod's `.floofy/config.json`, editable from the App page and
the FloofyCrew page):

| Key | Meaning |
|---|---|
| `default_folder` | folder the picker starts in |
| `idle_unload_minutes` | minutes an off-screen workspace stays warm (default 15, `0` never) |
| `engine.version` | pin the auto-installed openvscode-server release |
| `engine.command` | run your own engine instead (`{port}` `{token}` `{folder}` `{auth}` `{basepath}` `{extensions}`) |
| `engine.gallery` | `merged` (default), `openvsx` or `marketplace` |
| `mermaid.enabled` | `false` leaves ```` ```mermaid ```` fences as code blocks |
| `pane_min_body_px` | shortest a side-bar section can be dragged to (default 22, stock VS Code 120) |
| `quick_input_position` | where the command palette (every quick pick) opens: `center` (default, 25% down, horizontally centred — VS Code's own *Align Quick Input Center*, seeded once per browser that never positioned it) or `top` (stock: over the title bar) |
| `terminal_native_paste` | `auto` (default): inside the KiroCrew desktop app, where clipboard reads are denied, the terminal pastes through the browser's own paste event instead of the Clipboard API; `on` everywhere; `off` never |
| `user_settings_follow` | on (default): each profile's `settings.json` and `keybindings.json`, which the web workbench keeps in the browser per origin, are mirrored on the host, seeded into a browser that has none (a new tunnel port, another browser, the desktop app) and updated in a browser whose own copy was not edited since it last matched the host; a copy edited in that browser is never replaced; `off` leaves them in the browser only |
| `kas.idle_minutes` | minutes an idle `kiro-cli` child (Kiro modes) lives with no tab attached (default 30, `0` never) |
| `kas.kiro_cli` | path of the kiro-cli the hook runs (default: PATH, then `~/.local/bin/kiro-cli`) |

IDE-side settings (`kirocrew.*` in VS Code settings): `agent` and `specAgent`
(which crew agent chats and task runs use), `specEngine` (`kas`, the default, | `gateway`), `specAutopilot`, `specAutoResume`, `checkpoints`, `throttleRetries`,
`chatFontSize`, `chatWidth`, `toolCardDisplayMode`. The full table of both is
in [docs/reference.md](docs/reference.md#config-keys-mod-config).

## Requirements

- A KiroCrew gateway with FloofyCrew installed (`floofycrew` ^1.2, KiroCrew
  0.7+).
- An IDE engine on the gateway host: the auto-downloaded openvscode-server,
  or `openvscode-server` / `code-server` on PATH. The engine binds `127.0.0.1`
  only; the dashboard's own session guards the proxy.
- Network, all optional and declared in `floofy.json`: GitHub for the engine
  download, Open VSX and the Marketplace for extensions, jsDelivr for one pinned
  mermaid build.

## Development

```bash
git clone https://github.com/floofycrew/kirocrew-ide && cd kirocrew-ide
floofy dev . --follow                 # run this checkout live against your dashboard
floofy validate .                     # schema, hashes, parts, network
node --test tests/*.test.mjs          # the extension and chat webview
python tests/<name>_test.py           # the hook, one file at a time
```

The e2e probes under `tests/e2e/` drive a real workbench; the list is in
[docs/reference.md](docs/reference.md#tests). Design notes, the display-strategy
analysis and the bridge architecture: [DESIGN.md](DESIGN.md).

`github:floofycrew/kirocrew-ide` is the source of record; a release is a
`kirocrew-ide-X.Y.Z` tag there. The internal edition of KiroCrew installs the
same tag through its own package, which pins the tag in `PUBLIC_PIN` and adds
only its package file.

## License

MIT. The IDE engine you install has its own license (openvscode-server: MIT;
code-server: MIT; Microsoft's VS Code builds and marketplace have their own
terms — this mod ships none of them).

[Back to top](#kirocrew-ide)
