"""KiroCrew IDE — gateway-side engine supervisor.

Runs a VS Code web engine (openvscode-server by default) as a loopback-only
sidecar process and exposes a small control API to the mod's own UI parts:

    GET  status    — engine resolution, server liveness, embed URL
    POST start     — {"folder": "/abs/path"?} start (or reuse) the server
    POST stop      — terminate the server
    POST workspaces/open  — {"folder": "/abs"} one more folder on the same engine
    POST workspaces/close — {"folder": "/abs"} forget it (the engine stays up)
    GET  engines   — which engine binaries resolve on this host

Design notes (see DESIGN.md):
- The server binds 127.0.0.1 only and requires a per-start connection token,
  so nothing here opens the machine to the network.
- Server facts are persisted to <data_dir>/server.json so a gateway restart
  ADOPTS a still-running IDE instead of killing the user's editor.
- The subprocess is the mod's own child; `deactivate` leaves it running on
  purpose (a gateway reload must not close open files) — `stop` is explicit.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import hashlib
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import types
import tarfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile

try:
    from . import gallery  # the Loader imports this file as the `hook` package
    from . import kas
    from . import checkpoints
except ImportError:  # the unit tests load it as a bare module from its path
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("kirocrew_ide_gallery", os.path.join(os.path.dirname(os.path.abspath(__file__)), "gallery.py"))
    gallery = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(gallery)
    _spec = _ilu.spec_from_file_location("kirocrew_ide_kas", os.path.join(os.path.dirname(os.path.abspath(__file__)), "kas.py"))
    kas = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(kas)
    _spec = _ilu.spec_from_file_location("kirocrew_ide_checkpoints", os.path.join(os.path.dirname(os.path.abspath(__file__)), "checkpoints.py"))
    checkpoints = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(checkpoints)

STATE_FILE = "server.json"
ENGINE_LOG = "engine.log"
ENGINES_DIR = "engines"

# Same-origin proxy (see DESIGN.md "One port"): the workbench is served under
# this path ON THE DASHBOARD ORIGIN, so a remote host needs no second ssh
# forward — the dashboard port you already forward carries the IDE too. The
# engine runs with `--server-base-path <PROXY_BASE>` so every URL it emits
# lands here. Registered by `early(ctx)` through an after-hook on the host's
# own route registration, because it must be a RAW aiohttp route: the workbench
# needs a WebSocket for its extension host, and neither the mod route API nor
# the host's App Kit proxy carries an upgrade (App Kit strips `upgrade` /
# `connection` outright — apps/routes.py `_PROXY_HOP_HEADERS`).
PROXY_BASE = "/kirocrew-ide"
# armed: the import hook is in place / the host module is wrapped.
# registered: the aiohttp route actually exists on the running app.
_proxy_state = {"armed": False, "registered": False, "error": None}
# The registration outlives THIS module object: a Loader reload (`floofy
# install --now`, update) re-imports the hook with fresh globals while the raw
# route registered at gateway start stays on the aiohttp app. So the fact is
# also recorded on the host's routes module (see `_proxy_registered`), which
# lives as long as the process — otherwise a reloaded hook believed the proxy
# was gone and relaunched a working proxied engine into direct-port mode.
PROXY_RECORD_ATTR = "_floofy_kirocrew_ide_proxy"


def _proxy_registered():
    """Is the same-origin route live on the running gateway (any hook module object)?

    Only the RECORD counts — written by `_add_proxy_route` the moment the route
    is added. Until 0.38.10 a wrapped host function (the `__floofy_ide__` marker)
    counted too, as an upgrade path from hooks that wrote no record; but a wrapper
    can be in place and never run (KiroCrew 0.14 binds the function by name
    before the shim wraps it, see `_rebind_consumers`), and that false "live"
    launched the engine under `--server-base-path` with no route to serve it, so
    `/kirocrew-ide/…` fell through to the dashboard's own page: the App showed
    KiroCrew nested inside KiroCrew (2026-12-02).
    """
    if _proxy_state["registered"]:
        return True
    host_routes = sys.modules.get(ROUTES_MODULE)
    record = getattr(host_routes, PROXY_RECORD_ATTR, None)
    if record is not None:
        return bool(record.get("registered") and record.get("base") == PROXY_BASE)
    return False


def _proxy_armed_but_unreached():
    """The host's route builder carries our wrapper, yet the route never got added.

    The wrapper ran for nobody: the gateway built its routes through a reference
    it had bound BEFORE the wrap (`from kiro_crew.apps.routes import
    register_app_routes` in the dashboard's own routes module, an import KiroCrew
    0.14 does before it first imports `kiro_crew.platform.bootstrap`, where the
    early shim runs). Only a gateway restart, with `_rebind_consumers` in the
    shim, can give this process the route. Read at activate(), which runs after
    the host has built its routes, so the verdict is final for this process.
    """
    host_routes = sys.modules.get(ROUTES_MODULE)
    wrapped = getattr(host_routes, "register_app_routes", None)
    return bool(getattr(wrapped, "__floofy_ide__", False)) and not _proxy_registered()


#: What the status says while the route is missing from a process the shim did arm.
PROXY_UNREACHED_ERROR = ("the gateway built its routes before the shim's wrapper could run "
                         "(host import order); restart the gateway once to serve the IDE same-origin")
# Where the early hook can find the running engine: resolved at early() time,
# because a request may arrive before/without activate().
_data_dir_hint = {"path": None}

# Engine presets: command template rendered with {port} {token} {folder}.
# `engine.command` in the mod config overrides everything (string, shlex-split).
# NOTE on the connection token (measured on openvscode-server 1.109.5):
# `--connection-token T` makes the engine answer `?tkn=T` with a 302 that sets
# `vscode-tkn=T; SameSite=Lax`. The workbench is embedded in an IFRAME whose
# origin differs from the dashboard's (different port), so that Lax cookie is
# not returned on the redirected request and the engine answers a bare
# "Forbidden." — the token makes the IDE unembeddable, which is the whole
# product. The engine binds 127.0.0.1 only, so reachability is already limited
# to local processes; that is the same posture code-server's `--auth none`
# preset has always had here. Set `engine.token: true` in the mod config to
# restore the token (useful on a shared host, at the cost of embedding, where
# the App page's link-out still works).
PRESETS = {
    "openvscode-server": (
        "openvscode-server --host 127.0.0.1 --port {port} "
        "{auth} {basepath} {extensions} --accept-server-license-terms"
    ),
    "code-server": (
        # code-server has no URL token auth; run auth=none, loopback only.
        "code-server --bind-addr 127.0.0.1:{port} --auth none {extensions}"
    ),
}

# The bridge extension (extension/ in this mod): KiroCrew chat, agents,
# sessions and the spec workflow inside the workbench. It is a WEB extension
# (browser extension host) on purpose: the workbench is served on the
# dashboard's own origin through the same-origin proxy, so the extension
# reaches the dashboard's /api/* with the user's own session cookie — the IDE
# user IS the dashboard user, no second credential, nothing to mint or store.
# Provisioned unpacked into <data>/extensions/<publisher>.<name>-<version>/ on
# every engine start (so a mod update refreshes it) and handed to the engine
# with --extensions-dir; the engine's own user data dir is untouched.
EXTENSIONS_DIR = "extensions"
EXTENSION_SRC = "extension"
PREVIEW_SRC = "preview"
#: Shipped extensions, provisioned together: the bridge (browser host) and the spec preview (engine host).
EXTENSION_SRCS = (EXTENSION_SRC, PREVIEW_SRC)

# Auto-install source: openvscode-server GitHub releases (MIT). All hosts here
# are declared in the manifest's network.hosts[]; every request is https and
# re-checked on redirect (see _open_checked).
DOWNLOAD_REPO = "gitpod-io/openvscode-server"
DOWNLOAD_URL = (
    "https://github.com/{repo}/releases/download/"
    "openvscode-server-v{version}/openvscode-server-v{version}-linux-{arch}.tar.gz"
)
LATEST_API = "https://api.github.com/repos/{repo}/releases/latest"

_ctx = None
_install = {"state": "idle"}  # idle | resolving | downloading | extracting | done | error
_install_lock = threading.Lock()


# --------------------------------------------------------------- state file

def _state_path():
    base = str(_ctx.data_dir) if _ctx is not None else _data_dir_hint["path"]
    if not base:
        raise RuntimeError("no data dir known yet")
    return os.path.join(base, STATE_FILE)


def _read_state():
    try:
        with open(_state_path(), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _write_state(state):
    tmp = _state_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, _state_path())


def _clear_state():
    try:
        os.unlink(_state_path())
    except OSError:
        pass


# ------------------------------------------------------------------ engine

def _installed_engine():
    """Newest auto-installed engine binary under <data>/engines, or None."""
    root = os.path.join(str(_ctx.data_dir), ENGINES_DIR)
    best = None
    if os.path.isdir(root):
        for entry in sorted(os.listdir(root), reverse=True):
            binary = os.path.join(root, entry, "bin", "openvscode-server")
            if os.access(binary, os.X_OK):
                best = binary
                break
    return best


def _engine():
    """Resolve the engine: (name, template) or (None, None)."""
    configured = _ctx.config.get("engine.command")
    if configured:
        return ("custom", str(configured))
    for name, template in PRESETS.items():
        if shutil.which(name):
            return (name, template)
    installed = _installed_engine()
    if installed:
        return (
            "openvscode-server (auto-installed)",
            PRESETS["openvscode-server"].replace(
                "openvscode-server ", shlex.quote(installed) + " ", 1
            ),
        )
    return (None, None)


def _mod_dir():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _provision_extension():
    """Copy the shipped extensions into <data>/extensions as unpacked VS Code extensions; returns the extensions dir or None.

    Two extensions ship: `extension/` (the bridge: chat, specs, approvals; a
    `web` extension, it runs in the browser's extension host so it can reach
    the dashboard with the browser's own session) and `preview/` (the spec
    preview: a `workspace` extension that runs in the engine's host, the only
    place the built-in markdown extension picks markdown-it plugins up from).
    Older copies of each are removed so the workbench never sees two versions.
    Any failure is logged and skipped: the IDE must still start without them.
    """
    root = None
    for src_dir in EXTENSION_SRCS:
        provisioned = _provision_one(src_dir)
        if provisioned and src_dir == EXTENSION_SRC:
            root = provisioned
    return root


def _provision_one(src_dir):
    src = os.path.join(_mod_dir(), src_dir)
    manifest_path = os.path.join(src, "package.json")
    if not os.path.isfile(manifest_path):
        return None
    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        publisher, name, version = manifest["publisher"], manifest["name"], manifest["version"]
        root = os.path.join(str(_ctx.data_dir), EXTENSIONS_DIR)
        os.makedirs(root, exist_ok=True)
        prefix = "%s.%s-" % (publisher, name)
        target = os.path.join(root, prefix + version)
        for entry in os.listdir(root):
            if entry.startswith(prefix) and entry != os.path.basename(target):
                shutil.rmtree(os.path.join(root, entry), ignore_errors=True)
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(src, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "node_modules", ".git"))
        _vendor_into(target)
        _register_extension(root, "%s.%s" % (publisher, name), version, target)
        _ctx.log.info("%s extension provisioned: %s", "bridge" if src_dir == EXTENSION_SRC else "spec-preview", target)
        return root
    except Exception as error:  # noqa: BLE001 — the IDE starts without this extension
        _ctx.log.warning("%s extension not provisioned: %s", "bridge" if src_dir == EXTENSION_SRC else "spec-preview", error)
        return None


def _reregister_extension():
    """Rewrite our extensions.json entries for the copies ALREADY on disk; the folders are not touched.

    For a running engine the hook adopts (a Loader reload, a mod update): the
    engine keeps serving webview resources out of the provisioned folders, so
    they must not be re-copied under it, but a registry fix — 0.14.2's
    application scope — should reach the engine without a Stop/Start. Returns
    True when at least one entry was written.
    """
    written = False
    for src_dir in EXTENSION_SRCS:
        manifest_path = os.path.join(_mod_dir(), src_dir, "package.json")
        if not os.path.isfile(manifest_path):
            continue
        try:
            with open(manifest_path, "r", encoding="utf-8") as fh:
                manifest = json.load(fh)
            publisher, name, version = manifest["publisher"], manifest["name"], manifest["version"]
            root = os.path.join(str(_ctx.data_dir), EXTENSIONS_DIR)
            target = os.path.join(root, "%s.%s-%s" % (publisher, name, version))
            if not os.path.isdir(target):
                continue
            _register_extension(root, "%s.%s" % (publisher, name), version, target)
            written = True
        except Exception as error:  # noqa: BLE001 — the next start re-provisions anyway
            _ctx.log.warning("%s extension not re-registered: %s", src_dir, error)
    return written


#: Mermaid for the built-in preview AND the spec editor. Kiro's design.md is full
#: of ```mermaid fences; the engine has no renderer for them. The mod does not
#: ship the library (3.5 MB) but fetches ONE pinned, checksum-verified build the
#: first time an engine starts, keeps it under <data>/vendor and copies it into
#: both provisioned extensions as media/mermaid.min.js, where the spec editor's
#: webview and the preview extension's script load it. `mermaid.enabled: false`
#: in the mod config skips all of it; offline, the start goes on without diagrams
#: and the fetch is retried at the next start.
MERMAID_VERSION = "11.17.2"
MERMAID_SHA256 = "581ed7d74bd9048d0e3a91363927d72ef22942d7722546b27f7cc29e35390eb8"
MERMAID_URL = "https://cdn.jsdelivr.net/npm/mermaid@{version}/dist/mermaid.min.js"
MERMAID_FILE = "mermaid.min.js"
VENDOR_DIR = "vendor"
_mermaid = {"present": False, "version": None, "note": "not checked yet"}


def _mermaid_enabled():
    config = getattr(_ctx, "config", None) if _ctx else None
    value = config.get("mermaid.enabled") if hasattr(config, "get") else None
    return True if value is None else bool(value)


def _mermaid_path():
    return os.path.join(str(_ctx.data_dir), VENDOR_DIR, "mermaid-%s.min.js" % MERMAID_VERSION)


def _ensure_mermaid(fetch=None):
    """Make sure the pinned mermaid build is in <data>/vendor; never fails the engine start.

    `fetch(url) -> bytes` is replaceable for tests; the default goes through the
    manifest-allowlisted fetcher. The file is written only when its SHA-256
    matches the pin, so a tampered or truncated download is never installed.
    """
    if not _mermaid_enabled():
        _mermaid.update(present=False, version=None, note="disabled (mermaid.enabled is false)")
        return None
    path = _mermaid_path()
    if os.path.isfile(path):
        _mermaid.update(present=True, version=MERMAID_VERSION, note="vendored")
        return path
    try:
        if fetch is None:
            def fetch(url):
                with _open_checked(url, timeout=90) as reply:
                    return reply.read()
        data = fetch(MERMAID_URL.format(version=MERMAID_VERSION))
        digest = hashlib.sha256(data).hexdigest()
        if digest != MERMAID_SHA256:
            raise RuntimeError("checksum mismatch (%s…)" % digest[:12])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".part"
        with open(tmp, "wb") as out:
            out.write(data)
        os.replace(tmp, path)
        _mermaid.update(present=True, version=MERMAID_VERSION, note="downloaded")
        _ctx.log.info("mermaid %s vendored (%d bytes)", MERMAID_VERSION, len(data))
        return path
    except Exception as error:  # noqa: BLE001 — recorded, retried next start
        _mermaid.update(present=False, version=None, note="download failed: %s" % (str(error) or type(error).__name__)[:200])
        _ctx.log.warning("mermaid not vendored: %s", error)
        return None


def _vendor_into(target):
    """Copy the vendored mermaid into a provisioned extension's media/; drop the preview script entry when absent.

    The preview extension lists media/mermaid.min.js among its preview scripts;
    without the file the workbench would log a 404 for it on every preview, so
    the entry is removed from the provisioned copy's manifest instead.
    """
    src = _mermaid_path() if _mermaid_enabled() else None
    media = os.path.join(target, "media")
    if src and os.path.isfile(src):
        os.makedirs(media, exist_ok=True)
        shutil.copyfile(src, os.path.join(media, MERMAID_FILE))
        return True
    manifest_path = os.path.join(target, "package.json")
    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        scripts = (manifest.get("contributes") or {}).get("markdown.previewScripts")
        if isinstance(scripts, list) and any(MERMAID_FILE in str(x) for x in scripts):
            manifest["contributes"]["markdown.previewScripts"] = [x for x in scripts if MERMAID_FILE not in str(x)]
            with open(manifest_path, "w", encoding="utf-8") as fh:
                json.dump(manifest, fh, indent=2)
    except (OSError, ValueError):
        pass
    return False


#: Machine-scope settings the engine starts with. The Machine layer sits BELOW
#: the user's own settings.json, so anything the user changes in the IDE wins;
#: keys already present in the file are never overwritten. The built-in AI
#: chat (the right-hand panel that wants a Copilot/GitHub sign-in) is turned off
#: because KiroCrew's chat takes that place; the secondary side bar is opened
#: so the KiroCrew Chat view, which the extension moves there, is visible. The
#: sashes (the drag handles between the KiroCrew side-bar sections, the side
#: bar's edge, editor splits) are the stock 4px strip that lights up after a
#: 300ms hover; inside the dashboard that is hard to catch, so they are
#: served at 8px and light up after 100ms (both VS Code's own settings).
MACHINE_SETTINGS = {
    "chat.disableAIFeatures": True,
    "chat.commandCenter.enabled": False,
    "workbench.secondarySideBar.defaultVisibility": "visible",
    "workbench.startupEditor": "none",
    "workbench.sash.size": 8,
    "workbench.sash.hoverDelay": 100,
    "security.workspace.trust.startupPrompt": "once",
    "telemetry.telemetryLevel": "off",
}
MACHINE_SETTINGS_PATH = "~/.openvscode-server/data/Machine/settings.json"


def _seed_machine_settings(path=MACHINE_SETTINGS_PATH):
    """Add the missing MACHINE_SETTINGS keys to the engine's Machine settings; existing keys are kept."""
    target = os.path.expanduser(path)
    try:
        current = {}
        if os.path.isfile(target):
            with open(target, "r", encoding="utf-8") as fh:
                text = fh.read().strip()
            current = json.loads(text) if text else {}
            if not isinstance(current, dict):
                current = {}
        missing = {k: v for k, v in MACHINE_SETTINGS.items() if k not in current}
        if not missing:
            return False
        current.update(missing)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(current, fh, indent=2)
        os.replace(tmp, target)
        if _ctx is not None:
            _ctx.log.info("engine machine settings seeded: %s", ", ".join(sorted(missing)))
        return True
    except Exception as error:  # noqa: BLE001 — cosmetic defaults, never block a start
        if _ctx is not None:
            _ctx.log.warning("machine settings not seeded: %s", error)
        return False


def _register_extension(root, ext_id, version, target):
    """Keep VS Code's own registry of the extensions dir in step with the folder we provisioned.

    The workbench scans the user extensions dir against `extensions.json` (the
    list its installer writes) and `.obsolete` (folders it decided to drop): a
    folder that is not in the list is "Marked extension as removed" and never
    loaded — measured on openvscode-server 1.109.5, where 0.1.0 (the first copy,
    which the scanner had registered itself) loaded and every later version was
    silently obsoleted. So write the entry the installer would have written and
    drop our folder from `.obsolete`; other extensions' entries are kept.

    The entry is APPLICATION-SCOPED (`metadata.isApplicationScoped`), VS Code's
    "in every profile" flag. `<extensions-dir>/extensions.json` is only the
    DEFAULT profile's registry: a profile the user creates or imports gets its
    own `User/profiles/<id>/extensions.json`, which lists the extensions the
    import brought and nothing else, so a bridge registered in the default file
    alone vanishes the moment the user switches profile (seen on 0.14.1: an
    imported profile had every extension but ours). The profile scanner merges
    the default registry's application-scoped entries into every other
    profile, which is what the "Apply Extension to all Profiles" action sets.
    Not `isBuiltin`: a user extension flagged builtin without a system twin is
    dropped by the engine's dedup as an "obsolete builtin extension".
    """
    registry_path = os.path.join(root, "extensions.json")
    entries = []
    try:
        with open(registry_path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        entries = [e for e in loaded if isinstance(e, dict)
                   and (e.get("identifier") or {}).get("id", "").lower() != ext_id.lower()]
    except (OSError, ValueError):
        entries = []
    entries.append({
        "identifier": {"id": ext_id},
        "version": version,
        "location": {"$mid": 1, "path": os.path.realpath(target), "scheme": "file"},
        "relativeLocation": os.path.basename(target),
        "metadata": {"installedTimestamp": int(time.time() * 1000), "source": "kirocrew-ide", "isApplicationScoped": True},
    })
    with open(registry_path, "w", encoding="utf-8") as fh:
        json.dump(entries, fh)
    obsolete_path = os.path.join(root, ".obsolete")
    try:
        with open(obsolete_path, "r", encoding="utf-8") as fh:
            obsolete = json.load(fh)
        kept = {k: v for k, v in obsolete.items() if not k.startswith(ext_id + "-")}
        with open(obsolete_path, "w", encoding="utf-8") as fh:
            json.dump(kept, fh)
    except (OSError, ValueError):
        pass


def _engines_report():
    rows = []
    for name in PRESETS:
        rows.append({"name": name, "path": shutil.which(name)})
    return {
        "presets": rows,
        "installed": _installed_engine(),
        "install": dict(_install),
        "configured": _ctx.config.get("engine.command"),
        "hint": (
            "POST engines/install downloads openvscode-server (MIT, from"
            " github.com/" + DOWNLOAD_REPO + " releases) into this mod's data"
            " dir. Or install one on PATH yourself, or set engine.command in"
            " the mod config to a full command template with"
            " {port} {token} {folder}."
        ),
    }


# ------------------------------------------------------- engine installer

def _open_checked(url, timeout=30):
    """https-only fetch honouring the manifest allowlist on every redirect."""
    class _Guard(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            _ctx.http.check(newurl)  # raises FloofyNetworkDenied if off-list
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    _ctx.http.check(url)
    opener = urllib.request.build_opener(_Guard())
    request = urllib.request.Request(url, headers={"User-Agent": "kirocrew-ide-mod"})
    return opener.open(request, timeout=timeout)


def _resolve_latest_version():
    with _open_checked(LATEST_API.format(repo=DOWNLOAD_REPO)) as reply:
        tag = json.load(reply).get("tag_name", "")
    match = re.search(r"v(\d+\.\d+\.\d+)$", tag)
    if not match:
        raise RuntimeError("cannot parse latest release tag: %r" % tag)
    return match.group(1)


def _install_engine_worker(version):
    try:
        if not version:
            _install.update(state="resolving")
            version = _resolve_latest_version()
        arch = "arm64" if platform.machine() in ("aarch64", "arm64") else "x64"
        url = DOWNLOAD_URL.format(repo=DOWNLOAD_REPO, version=version, arch=arch)
        root = os.path.join(str(_ctx.data_dir), ENGINES_DIR)
        os.makedirs(root, exist_ok=True)
        archive = os.path.join(root, "download-v%s.tar.gz" % version)
        _install.update(state="downloading", version=version, url=url, bytes=0)
        _ctx.log.info("engine download: %s", url)
        with _open_checked(url, timeout=60) as reply, open(archive, "wb") as out:
            while True:
                chunk = reply.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                _install["bytes"] = _install.get("bytes", 0) + len(chunk)
        _install.update(state="extracting")
        with tarfile.open(archive, "r:gz") as tar:
            tar.extractall(root, filter="data")
        os.unlink(archive)
        binary = _installed_engine()
        if not binary:
            raise RuntimeError("archive extracted but no engine binary found")
        _install.update(state="done", binary=binary)
        _ctx.log.info("engine installed: %s", binary)
    except Exception as error:  # noqa: BLE001 — reported through the route
        _install.update(state="error", error=str(error))
        _ctx.log.warning("engine install failed: %s", error)


def _engines_install(request):
    body = {}
    try:
        body = request.json() or {}
    except Exception:
        pass
    with _install_lock:
        if _install.get("state") in ("resolving", "downloading", "extracting"):
            return (409, {"error": "install already running", "install": dict(_install)})
        _install.clear()
        _install.update(state="resolving")
        worker = threading.Thread(
            target=_install_engine_worker,
            args=(body.get("version") or _ctx.config.get("engine.version"),),
            daemon=True,
        )
        worker.start()
    return {"started": True, "install": dict(_install),
            "note": "poll GET engines for progress"}


# A PREDICTABLE port matters: dashboards are commonly reached over an ssh
# port-forward, and the browser loads the IDE iframe from 127.0.0.1:<port> on
# the BROWSER's machine — so the user must be able to forward the engine port
# alongside the dashboard's. Default base 35476 (dashboard default 5476 + 30000),
# scanning a few upwards; `engine.port` in the mod config pins it exactly.
PORT_BASE = 35476
PORT_SCAN = 10


def _port_free(port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            # Node's listener binds with SO_REUSEADDR (libuv's default on Unix), so a
            # port whose last engine left connections in TIME_WAIT is free for the
            # engine; probe the same way, or the leftovers push it to the next port.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            return True
    except OSError:
        return False


#: How long a relaunch waits for the stopped engine's port to come back. The
#: engine is `sh` wrapping `node`; `_stop` watches the wrapper's pid, which dies
#: at once on SIGTERM while node is still closing its listener and extension
#: hosts, so the port read busy ~250 ms later and `_pick_port` moved to the next
#: one. That flipped the engine between 35476 and 35477 on EVERY relaunch (each
#: new bridge version relaunches), and the workbench keys which profile a
#: folder opens in by `vscode-remote://127.0.0.1:<port>/<folder>`: every other
#: relaunch brought back the other port's stale entries, so a folder given a
#: profile on one port opened in Default on the other (2026-11-05).
PORT_RELEASE_WAIT = 5.0


def _wait_port_free(port, timeout=None):
    """True once `port` can be bound, polling up to `timeout` seconds (PORT_RELEASE_WAIT)."""
    deadline = time.time() + (PORT_RELEASE_WAIT if timeout is None else timeout)
    while True:
        if _port_free(port):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.1)


def _pick_port():
    pinned = _ctx.config.get("engine.port")
    if pinned:
        port = int(pinned)
        if not _port_free(port):
            raise RuntimeError("configured engine.port %d is in use" % port)
        return port
    # A relaunch keeps the port the engine had, so the workbench's remoteAuthority
    # (and every association keyed with it) stays put.
    last = _ctx.state.get("last_port") if isinstance(getattr(_ctx, "state", None), dict) else None
    if last and _wait_port_free(int(last)):
        return int(last)
    for port in range(PORT_BASE, PORT_BASE + PORT_SCAN):
        if _port_free(port):
            return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _embed_url(state, folder=None):
    """Where the browser should load the workbench from.

    Same-origin proxy path when it is live (no extra ssh forward on a remote
    host); otherwise the engine's own loopback port, which the user must
    forward themselves. `folder` picks the workspace the document opens
    (default: the engine's first); one engine serves any number of them.
    """
    if not state:
        return None
    query = []
    if state.get("token"):
        query.append("tkn=" + state["token"])
    folder = folder or state.get("folder")
    if folder:
        query.append("folder=" + folder)
    suffix = "?" + "&".join(query) if query else ""
    if state.get("proxied") and _proxy_registered():
        return PROXY_BASE + "/" + suffix
    return "http://127.0.0.1:%d/%s" % (state["port"], suffix)


def _workspaces(state):
    """The folders open on the engine, oldest first (the start folder leads).

    One engine serves every workspace: each is just another workbench
    document with its own `?folder=`. The list lives in the engine's persisted
    state so it survives a gateway restart with the engine, and is cleared
    with it on stop.
    """
    if not state:
        return []
    out, seen = [], set()
    for folder in list(state.get("workspaces") or []) + ([state["folder"]] if state.get("folder") else []):
        if folder and _same_dir_key(folder) not in seen:
            out.append(folder)
            seen.add(_same_dir_key(folder))
    return out


def _same_dir_key(folder):
    """One key per directory however it is spelled (~, symlinked /local/home, trailing slash)."""
    return os.path.realpath(os.path.expanduser(str(folder))).rstrip("/") or "/"


def _workspace_rows(state):
    return [{"folder": f, "name": os.path.basename(f.rstrip("/")) or f, "embedUrl": _embed_url(state, f),
             "progress": _spec_progress(f)}
            for f in _workspaces(state)]


# ------------------------------------------------------------ spec progress

SPECS_DIR = os.path.join(".kiro", "specs")
TASKS_FILE = "tasks.md"
TASKS_MAX_BYTES = 2 * 1024 * 1024
# One line of tasks.md in Kiro's grammar (the extension's parseTaskLine, same regex): a list
# bullet, a box in one of the four states, an optional `*` (or `\*`) mark, then the text.
TASK_LINE_RE = re.compile(r"^(\s*)([-*+])\s+\[([ xX\-~])\](\\?\*?)\s+(.+)$")
_progress_cache = {}   # tasks.md path -> (mtime_ns, size, counts)


def _count_tasks(text):
    """Count the task boxes of one tasks.md by state: every box counts, a parent task's as much as a sub-task's.

    `done` is `[x]`; `inProgress` `[-]` and `queued` `[~]` are what Kiro's Task
    Orchestrator writes while it runs; `optional` counts the `*`-marked boxes
    (they are in `total` too — the file's own checkboxes are the measure).
    """
    counts = {"total": 0, "done": 0, "inProgress": 0, "queued": 0, "optional": 0}
    for line in str(text).splitlines():
        m = TASK_LINE_RE.match(line)
        if not m:
            continue
        counts["total"] += 1
        mark = m.group(3).lower()
        if mark == "x":
            counts["done"] += 1
        elif mark == "-":
            counts["inProgress"] += 1
        elif mark == "~":
            counts["queued"] += 1
        if m.group(4):
            counts["optional"] += 1
    return counts


def _tasks_counts(path):
    """The counts for one tasks.md, re-read only when its mtime or size changed."""
    try:
        st = os.stat(path)
    except OSError:
        _progress_cache.pop(path, None)
        return None
    key = (st.st_mtime_ns, st.st_size)
    cached = _progress_cache.get(path)
    if cached and cached[0] == key[0] and cached[1] == key[1]:
        return cached[2]
    if st.st_size > TASKS_MAX_BYTES:
        counts = {"total": 0, "done": 0, "inProgress": 0, "queued": 0, "optional": 0}
    else:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                counts = _count_tasks(fh.read())
        except OSError:
            return None
    _progress_cache[path] = (key[0], key[1], counts)
    return counts


def _specs_root(folder):
    """The directory whose `.kiro/specs` counts for `folder`: the folder itself, else its nearest ancestor with one.

    A package opened on its own inside a Brazil workspace (`<ws>/src/<Package>`) has
    no `.kiro/specs` of its own: the spec that governs it was written at the
    workspace root (Kiro's engine writes to the workspace path of the window that
    ran it), so until 0.38.8 the package window showed no completeness at all
    while the root window did (2026-11-30). The walk stops below the home
    directory (`~/.kiro` is Kiro's global config, not a workspace's specs) and the
    filesystem root. Returns the absolute directory, or None when neither the
    folder nor any ancestor has a specs directory.
    """
    current = os.path.abspath(os.path.expanduser(str(folder)))
    home = os.path.abspath(os.path.expanduser("~"))
    while True:
        if os.path.isdir(os.path.join(current, SPECS_DIR)):
            return current
        parent = os.path.dirname(current)
        if parent == current or parent == home or parent == os.path.abspath(os.sep):
            return None
        current = parent


def _spec_progress(folder):
    """Task completeness of a workspace from its `.kiro/specs/*/tasks.md` files.

    Returns {"done", "total", "inProgress", "queued", "optional", "specs": [...]} with one
    entry per spec directory that has a tasks.md (name-sorted; each with its own counts
    and the file's workspace-relative path), the top-level counts being their sum — so
    several specs combine into one percentage and the rows are its breakdown. The specs
    directory is the folder's own, else the nearest ancestor's (`_specs_root`); when it is
    an ancestor's the record carries `specsRoot` (that directory, absolute) and the rows'
    paths are relative to the folder (`../../.kiro/specs/<name>/tasks.md`). `None` when
    neither has a specs directory; a folder whose specs hold no boxes yet reports total 0.
    Never raises: a progress read must not break `status`.
    """
    try:
        folder_abs = os.path.abspath(os.path.expanduser(str(folder)))
        base = _specs_root(folder_abs)
        if base is None:
            return None
        root = os.path.join(base, SPECS_DIR)
        prefix = "" if base == folder_abs else os.path.relpath(base, folder_abs)
        try:
            names = sorted(os.listdir(root))
        except OSError:
            return None
        specs = []
        for name in names:
            path = os.path.join(root, name, TASKS_FILE)
            counts = _tasks_counts(path)   # None: no tasks.md there (and its stale cache entry is dropped)
            if counts is None:
                continue
            spec_dir = os.path.join(prefix, SPECS_DIR, name) if prefix else os.path.join(SPECS_DIR, name)
            specs.append(dict(counts, name=name, dir=spec_dir, tasks=os.path.join(spec_dir, TASKS_FILE)))
        total = {"total": 0, "done": 0, "inProgress": 0, "queued": 0, "optional": 0}
        for spec in specs:
            for key in total:
                total[key] += spec[key]
        total["specs"] = specs
        if prefix:
            total["specsRoot"] = base
        return total
    except Exception:  # noqa: BLE001 - diagnostics only; status must stay up
        return None


def _add_workspace(state, folder):
    """Record `folder` on the running engine (idempotent); returns the rows."""
    folders = _workspaces(state)
    if _same_dir_key(folder) not in {_same_dir_key(f) for f in folders}:
        folders.append(folder)
    state["workspaces"] = folders
    _write_state(state)
    _remember_folder(folder)
    return _workspace_rows(state)


def _workspaces_open(request):
    """POST workspaces/open {"folder": "/abs"} — open another folder on the running engine.

    Starts the engine with that folder when none runs. The browser side gives
    the new workspace its own workbench document; nothing already open reloads.
    """
    body = {}
    try:
        body = request.json() or {}
    except Exception:
        pass
    folder = os.path.normpath(os.path.expanduser(str(body.get("folder") or "")))
    if not body.get("folder"):
        return (400, {"error": "folder is required"})
    if not os.path.isdir(folder):
        return (400, {"error": "folder does not exist: %s" % folder})
    state = _live_state()
    if not state:
        return _start(_JsonRequest({"folder": folder}))
    rows = _add_workspace(state, folder)
    _ctx.log.info("workspace opened: %s (%d open)", folder, len(rows))
    return {"running": True, "workspaces": rows, "server": state, "embedUrl": _embed_url(state)}


def _workspaces_close(request):
    """POST workspaces/close {"folder": "/abs"} — forget a folder; the engine keeps running.

    Any workspace can go, the start folder included (the engine serves folders
    per document, it is not bound to the one it was launched with); the first
    remaining one becomes the engine's lead folder. Closing the last leaves the
    engine up with nothing open, so the next open is instant.
    """
    body = {}
    try:
        body = request.json() or {}
    except Exception:
        pass
    folder = str(body.get("folder") or "")
    state = _live_state()
    if not state:
        return {"running": False, "workspaces": []}
    folders = [f for f in _workspaces(state) if _same_dir_key(f) != _same_dir_key(folder)] if folder else _workspaces(state)
    state["workspaces"] = folders
    state["folder"] = folders[0] if folders else None
    _write_state(state)
    if _ctx is not None and _ctx.state.get("server"):
        _ctx.state["server"]["folder"] = state["folder"]
    _ctx.log.info("workspace closed: %s (%d open)", folder, len(folders))
    return {"running": True, "workspaces": _workspace_rows(state), "server": state, "embedUrl": _embed_url(state)}


class _JsonRequest:
    """A stand-in request carrying a JSON body, for one route to call another."""

    def __init__(self, body):
        self._body = body
        self.query = {}

    def json(self):
        return self._body


def _live_state():
    """The persisted server, verified alive; clears stale records.

    A stale record's port is remembered for `_pick_port` before it goes: an engine
    that died with the gateway (the 2026-11-06 19:51 restart took pid 3056392 with
    it) is found dead by the next hook load, and until 0.30.11 that load dropped
    the record and the first `Start` scanned from the base again, so a week on
    35477 ended on 35476 and every workspace's UI state (keyed by the folder URI
    with the engine's authority) started over. `_stop` remembers the port the same
    way for a relaunch it performs itself.
    """
    state = _read_state()
    if not state:
        return None
    if _pid_alive(state.get("pid")) and _port_open(state.get("port", 0)):
        return state
    port = state.get("port")
    if port and isinstance(getattr(_ctx, "state", None), dict):
        _ctx.state["last_port"] = int(port)
    _clear_state()
    return None


# ------------------------------------------------------------------ routes

def _host_label():
    """The short host name the IDE tab is labelled with ("<host> IDE")."""
    try:
        return (socket.gethostname() or "").split(".")[0] or "this host"
    except OSError:
        return "this host"


IDLE_UNLOAD_DEFAULT_MIN = 15
IDLE_UNLOAD_CHOICES = (0, 5, 15, 30, 60)


def _idle_unload_minutes():
    """Minutes an inactive workspace document stays warm before the layer unloads it (0 = never).

    A warm document is a full workbench renderer on the client and an extension
    host plus file watcher on the host; dropping the iframe frees both at once
    (the client sends the protocol disconnect on unload). The limit is a mod
    config key so every client of this host shares it.
    """
    raw = _ctx.config.get("idle_unload_minutes") if _ctx else None
    if raw is None:
        return IDLE_UNLOAD_DEFAULT_MIN
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return IDLE_UNLOAD_DEFAULT_MIN
    return max(0, value)


def _set_idle_unload(request):
    """POST settings/idle-unload {"minutes": N} — 0 = never; shared by every client of this host."""
    body = {}
    try:
        body = request.json() or {}
    except Exception:
        pass
    try:
        minutes = int(body.get("minutes"))
    except (TypeError, ValueError, AttributeError):
        return (400, {"error": "minutes must be an integer (0 = never)"})
    if minutes < 0 or minutes > 24 * 60:
        return (400, {"error": "minutes must be 0..1440"})
    _ctx.config.set("idle_unload_minutes", minutes)
    return {"idleUnloadMinutes": minutes}


def _status(_request):
    state = _live_state()
    name, _ = _engine()
    return {
        "running": bool(state),
        "engine": name,
        "host": _host_label(),
        "server": state,
        "embedUrl": _embed_url(state),
        "workspaces": _workspace_rows(state),
        "idleUnloadMinutes": _idle_unload_minutes(),
        "health": _engine_health(state) if state else {"stuck": False, "reason": None, "silentBridges": 0, "aliveAt": None, "lastConnection": None, "lastServe": None},
        "heapMb": _engine_heap_mb(),
        "gallery": _gallery_status(),
        "mermaid": dict(_mermaid),
        "proxy": {
            "registered": _proxy_registered(),
            "base": PROXY_BASE,
            "error": _proxy_state["error"],
            "inUse": bool(state and state.get("proxied")),
            # Counters the layer's wake guard reads: a document it just created
            # must raise `opened` within its budget, or it is reloaded once.
            "websockets": dict(_ws_stats),
        },
    }


def _mode_mismatch(state):
    """True when a live engine serves in a mode the proxy state no longer matches.

    An engine adopted across a gateway restart may have been launched while the
    proxy was not registered (direct-port mode, no `--server-base-path`); once
    the proxy is live that engine cannot be served same-origin and the page
    would fall back to "forward that port too". The reverse (proxied engine,
    proxy gone) is just as unreachable. Either way the engine must be relaunched.
    """
    if not state:
        return False
    if bool(state.get("proxied")) != _proxy_registered():
        return True
    # The bridge extension is provisioned at launch: an engine started by an
    # older mod (or before the extension existed) runs without it, or with a
    # stale copy, until relaunched.
    return (state.get("bridge") or None) != (_extension_version() or None)


def _extension_version():
    """Version of the bundled bridge extension, or None when the mod ships none."""
    try:
        with open(os.path.join(_mod_dir(), EXTENSION_SRC, "package.json"), "r", encoding="utf-8") as fh:
            return str(json.load(fh).get("version") or "") or None
    except (OSError, ValueError):
        return None


def _start(request):
    state = _live_state()
    if state and _mode_mismatch(state):
        # Relaunch under the current mode rather than keep an unreachable engine.
        _ctx.log.info("engine pid=%s serves in %s mode but the proxy is %s; relaunching",
                      state.get("pid"), "proxied" if state.get("proxied") else "direct",
                      "live" if _proxy_registered() else "unavailable")
        _stop(None)
        state = None
    body = {}
    try:
        body = request.json() or {}
    except Exception:
        pass
    if state:
        # Already up: a folder posted now is one more workspace on the same
        # engine (the App page's Start with a new folder), never a relaunch.
        folder = body.get("folder")
        if folder:
            folder = os.path.normpath(os.path.expanduser(str(folder)))
            if not os.path.isdir(folder):
                return (400, {"error": "folder does not exist: %s" % folder})
            _add_workspace(state, folder)
        return {"running": True, "server": state, "embedUrl": _embed_url(state),
                "workspaces": _workspace_rows(state), "note": "already running"}

    folder = os.path.expanduser(
        str(body.get("folder") or _ctx.config.get("default_folder") or "~")
    )
    if not os.path.isdir(folder):
        return (400, {"error": "folder does not exist: %s" % folder})

    name, template = _engine()
    if not template:
        return (409, {"error": "no engine found", "engines": _engines_report()})

    try:
        port = _pick_port()
    except (RuntimeError, ValueError) as error:
        return (409, {"error": str(error)})
    # A token is opt-in: it breaks iframe embedding (see the PRESETS note).
    want_token = bool(_ctx.config.get("engine.token"))
    token = secrets.token_urlsafe(24) if want_token else ""
    auth = "--connection-token " + token if want_token else "--without-connection-token"
    # With the same-origin proxy live the engine must emit its URLs under the
    # proxy path; without it, it serves from its own root on the direct port.
    proxied = _proxy_registered()
    basepath = "--server-base-path " + PROXY_BASE if proxied else ""
    _ensure_mermaid()  # one pinned download, then copied into the provisioned extensions
    extensions_dir = _provision_extension()
    extensions = "--extensions-dir " + shlex.quote(extensions_dir) if extensions_dir else ""
    _seed_machine_settings()
    _apply_gallery()  # product.json is read at engine start: aim it before launching
    # Format BEFORE splitting: `{auth}`/`{basepath}`/`{extensions}` expand to two
    # argv words (or none). The folder is shell-quoted so a path with spaces survives.
    command = shlex.split(
        template.format(port=port, token=token, auth=auth, basepath=basepath,
                        extensions=extensions, folder=shlex.quote(folder))
    )
    log_path = os.path.join(str(_ctx.data_dir), ENGINE_LOG)
    with open(log_path, "ab") as log:
        log.write(("\n--- start %s ---\n" % time.strftime("%FT%T")).encode())
        proc = subprocess.Popen(
            command, stdout=log, stderr=subprocess.STDOUT,
            cwd=folder, start_new_session=True, env=_engine_env(),
        )

    deadline = time.time() + 15
    while time.time() < deadline:
        if proc.poll() is not None:
            return (500, {"error": "engine exited with %s (see %s)"
                          % (proc.returncode, log_path)})
        if _port_open(port):
            break
        time.sleep(0.25)
    else:
        proc.terminate()
        return (500, {"error": "engine did not open port %d in time" % port})

    state = {"pid": proc.pid, "port": port, "token": token, "proxied": proxied,
             "bridge": _extension_version() if extensions_dir else None,
             "folder": folder, "engine": name, "startedAt": time.time()}
    _write_state(state)
    _remember_folder(folder)
    _ctx.state["server"] = {"port": port, "folder": folder, "engine": name}
    _ctx.log.info("engine %s started: pid=%d port=%d folder=%s",
                  name, proc.pid, port, folder)
    return {"running": True, "server": state, "embedUrl": _embed_url(state),
            "workspaces": _workspace_rows(state)}


#: V8 heap ceiling (MB) for the engine and every node child it spawns — above
#: all the EXTENSION HOSTS. Node's default is ~4 GB; on 2026-10-20 the host for
#: a large folder (a home directory: CloudFormation LSP, spell checker, Java,
#: AWS Toolkit) reached it and died ("Reached heap limit", SIGABRT), after which the
#: engine kept answering HTTP but serviced no new workbench connection — the
#: blank page that survived client reloads. A ceiling, not a reservation: memory
#: is only used when a host needs it. `engine.heap_mb` in the mod config (0 = node's default).
ENGINE_HEAP_MB_DEFAULT = 8192


def _engine_heap_mb():
    raw = _ctx.config.get("engine.heap_mb") if _ctx else None
    if raw is None:
        return ENGINE_HEAP_MB_DEFAULT
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return ENGINE_HEAP_MB_DEFAULT


def _engine_env():
    """The engine's environment: ours plus the heap ceiling in NODE_OPTIONS.

    The server passes its environment to the extension hosts unchanged (it
    only remaps VSCODE_NODE_OPTIONS for terminals), so NODE_OPTIONS on the
    engine process is the one place that reaches every host. An existing
    `--max-old-space-size` in the inherited NODE_OPTIONS is replaced, anything
    else in it is kept.
    """
    env = dict(os.environ)
    heap = _engine_heap_mb()
    if not heap:
        return env
    words = [w for w in shlex.split(env.get("NODE_OPTIONS", "")) if not w.startswith("--max-old-space-size")]
    words.append("--max-old-space-size=%d" % heap)
    env["NODE_OPTIONS"] = " ".join(words)
    return env


def _stop(_request):
    state = _read_state()
    if not state:
        return {"running": False, "note": "not running"}
    pid = state.get("pid")
    if _pid_alive(pid):
        try:
            # start_new_session=True made the engine a group leader.
            os.killpg(int(pid), signal.SIGTERM)
        except OSError:
            os.kill(int(pid), signal.SIGTERM)
        for _ in range(20):
            if not _pid_alive(pid):
                break
            time.sleep(0.25)
        if _pid_alive(pid):
            try:
                os.killpg(int(pid), signal.SIGKILL)
            except OSError:
                pass
    # The wrapper is gone; node, which holds the listener, may not be. Wait for the
    # port so the relaunch can take it again, and remember it for `_pick_port`.
    port = state.get("port")
    if port:
        if not _wait_port_free(int(port)):
            _ctx.log.warning("engine port %s still busy %.0fs after the stop; the relaunch may move", port, PORT_RELEASE_WAIT)
        _ctx.state["last_port"] = int(port)
    _clear_state()
    _ctx.state.pop("server", None)
    _ctx.log.info("engine stopped (pid=%s)", pid)
    return {"running": False}


def _relaunch(_request):
    """POST relaunch — stop the engine and start it again with the same workspaces.

    The App page's remedy for a stuck engine (status.health.stuck), and the
    cure that worked by hand on 2026-10-20. Every open workbench document
    reconnects on its own once the new engine listens.
    """
    state = _read_state()
    if not state:
        return (409, {"error": "not running"})
    folders = _workspaces(state)
    first = folders[0] if folders else state.get("folder")
    _ctx.log.info("relaunching engine pid=%s on request (%d workspace(s))", state.get("pid"), len(folders))
    _stop(None)
    result = _start(_FolderRequest(first))
    if isinstance(result, tuple):
        return result
    fresh = result.get("server")
    if fresh:
        for folder in folders[1:]:
            if os.path.isdir(folder):
                _add_workspace(fresh, folder)
        result["workspaces"] = _workspace_rows(fresh)
    # The old engine's bridges and serves say nothing about the new one.
    _html_serves.clear()
    _bridges.clear()
    _engine_alive_at["t"] = None
    result["note"] = "relaunched"
    return result


# ------------------------------------------------- merged gallery (Open VSX + Marketplace)

#: See hook/gallery.py. The service lives for the gateway process: it starts on
#: activate (or the first engine start) and the auto-installed engine's
#: product.json is pointed at it. The PORT IS STABLE across Loader reloads
#: (first free of GALLERY_PORT_BASE.., or `engine.gallery_port`; deactivate
#: closes the listener so the reload binds the same one): the running engine's
#: server-side gallery client read product.json at ITS start and would keep
#: calling a dead port otherwise, and every reload used to leave the old
#: listener behind in the gateway process (four were found on 2026-10-22).
#: Only the auto-installed engine is touched: a PATH engine's product.json is
#: not ours to edit (set engine.gallery to "openvsx" to leave even ours alone).
_gallery = {"service": None, "error": None}
_gallery_lock = threading.Lock()
GALLERY_PORT_BASE = PORT_BASE + PORT_SCAN  # just above the engine's own range


def _gallery_mode():
    raw = (_ctx.config.get("engine.gallery") if _ctx else None) or "merged"
    raw = str(raw).strip().lower()
    return raw if raw in gallery.MODES else "merged"


def _gallery_port():
    """The port the gallery binds: pinned, else the first free of its range, else any."""
    pinned = _ctx.config.get("engine.gallery_port") if _ctx else None
    if pinned:
        port = int(pinned)
        if not _port_free(port):
            raise RuntimeError("configured engine.gallery_port %d is in use" % port)
        return port
    for port in range(GALLERY_PORT_BASE, GALLERY_PORT_BASE + PORT_SCAN):
        if _port_free(port):
            return port
    return 0


def _close_leaked_galleries():
    """Shut gallery listeners that earlier module instances left serving.

    Before deactivate closed the gallery, every Loader reload left the previous
    instance's server thread alive in the gateway process (its module gone, the
    socket not). The thread is the only handle left: it is named, and its target
    is the server's own serve_forever, so the server is reachable from it.
    """
    for thread in threading.enumerate():
        if thread.name != "kirocrew-ide-gallery" or not thread.is_alive():
            continue
        server = getattr(getattr(thread, "_target", None), "__self__", None)
        if server is None or not hasattr(server, "shutdown"):
            continue
        try:
            port = server.server_address[1]
            server.shutdown()
            server.server_close()
            _ctx.log.info("gallery: closed a listener left on port %d by an earlier reload", port)
        except Exception as error:  # noqa: BLE001
            _ctx.log.warning("gallery: could not close a leaked listener: %s", error)


def _gallery_fetch(url, data, headers):
    """Upstream gallery calls go through the manifest-checked opener (hosts fixed, https only)."""
    _ctx.http.check(url)
    request = urllib.request.Request(url, data=data, headers=dict(headers, **{"User-Agent": "kirocrew-ide-mod"}))
    with urllib.request.urlopen(request, timeout=gallery.UPSTREAM_TIMEOUT) as reply:
        return reply.read()


def _engine_product_json():
    binary = _installed_engine()
    if not binary:
        return None
    path = os.path.join(os.path.dirname(os.path.dirname(binary)), "product.json")
    return path if os.path.isfile(path) else None


def _apply_gallery():
    """Start the merged gallery (once) and point the auto-installed engine's product.json at it."""
    mode = _gallery_mode()
    product = _engine_product_json()
    with _gallery_lock:
        try:
            if mode == "openvsx":
                if _gallery["service"]:
                    _gallery["service"].stop()
                    _gallery["service"] = None
                if product:
                    gallery.restore_product_json(product, _ctx.log.info)
                _gallery["error"] = None
                return None
            service = _gallery["service"]
            if service and service.mode != mode:
                service.stop()
                service = None
            if not service:
                _close_leaked_galleries()
                service = gallery.Gallery(mode, _gallery_fetch, _ctx.log.warning)
                service.start(_gallery_port())
                _gallery["service"] = service
                _ctx.log.info("merged gallery (%s) listening on %s", mode, service.service_url)
            if product:
                gallery.point_product_json(product, service.product_gallery(), _ctx.log.info)
            _gallery["error"] = None
            return service.service_url
        except Exception as error:  # noqa: BLE001 — the engine still has its own store
            _gallery["error"] = str(error)
            _ctx.log.warning("merged gallery unavailable: %s", error)
            return None


def _gallery_status():
    service = _gallery["service"]
    return {"mode": _gallery_mode(), "url": service.service_url if service else None,
            "stores": [s["id"] for s in service.stores] if service else [], "error": _gallery["error"],
            "productJson": _engine_product_json(),
            # The last requests the gallery answered (method, path, status, a
            # query's text and hit count): empty after a search means the view
            # never reached it — the page's productConfiguration is then the
            # first thing to check, not the merge.
            "recent": list(service.recent) if service else []}


# ------------------------------------------------- extensions from the Marketplace

#: The engine's own store is Open VSX (its product.json), where many Marketplace
#: extensions were never published. The App page's "Install from Marketplace URL"
#: box takes a marketplace.visualstudio.com item link (or a bare publisher.name),
#: downloads that extension's VSIX from the Marketplace's public asset endpoint
#: and installs it with the engine's own CLI into the mod's extensions dir — the
#: same thing the workbench's "Install from VSIX…" does, without the detour
#: through the user's machine. The user asks for each one by hand; nothing here
#: queries the Marketplace on its own.
MARKETPLACE_HOST = "marketplace.visualstudio.com"
MARKETPLACE_QUERY = "https://marketplace.visualstudio.com/_apis/public/gallery/extensionquery"
MARKETPLACE_VSIX = ("https://marketplace.visualstudio.com/_apis/public/gallery/publishers/"
                    "{publisher}/vsextensions/{name}/{version}/vspackage")
_EXT_ID_RE = re.compile(r"^([A-Za-z0-9][\w-]*)\.([A-Za-z0-9][\w-]*)$")
_ext_install = {"state": "idle"}  # idle | resolving | downloading | installing | done | error
_ext_install_lock = threading.Lock()


def _parse_marketplace_ref(text):
    """`publisher.name` from a Marketplace item URL or a bare id; None when it is neither."""
    text = (text or "").strip()
    if not text:
        return None
    match = _EXT_ID_RE.match(text)
    if match:
        return match.group(1), match.group(2)
    try:
        parsed = urllib.parse.urlparse(text)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != MARKETPLACE_HOST:
        return None
    item = urllib.parse.parse_qs(parsed.query).get("itemName", [""])[0]
    match = _EXT_ID_RE.match(item)
    return (match.group(1), match.group(2)) if match else None


def _marketplace_lookup(publisher, name):
    """The extension's display name and latest version from the Marketplace, or raises."""
    body = json.dumps({"filters": [{"criteria": [{"filterType": 7, "value": "%s.%s" % (publisher, name)}]}],
                       "flags": 914}).encode("utf-8")
    _ctx.http.check(MARKETPLACE_QUERY)
    request = urllib.request.Request(MARKETPLACE_QUERY, data=body, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json;api-version=3.0-preview.1",
        "User-Agent": "kirocrew-ide-mod"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        results = json.load(reply).get("results") or []
    extensions = (results[0].get("extensions") if results else None) or []
    if not extensions:
        raise RuntimeError("%s.%s is not on the Marketplace" % (publisher, name))
    ext = extensions[0]
    versions = [v for v in ext.get("versions") or [] if not v.get("targetPlatform")] or ext.get("versions") or []
    if not versions:
        raise RuntimeError("%s.%s has no downloadable version" % (publisher, name))
    return ext.get("displayName") or name, versions[0]["version"]


def _install_marketplace_worker(publisher, name):
    try:
        display, version = _marketplace_lookup(publisher, name)
        _ext_install.update(state="downloading", display=display, version=version, bytes=0)
        url = MARKETPLACE_VSIX.format(publisher=publisher, name=name, version=version)
        root = os.path.join(str(_ctx.data_dir), "vsix")
        os.makedirs(root, exist_ok=True)
        vsix = os.path.join(root, "%s.%s-%s.vsix" % (publisher, name, version))
        with _open_checked(url, timeout=60) as reply, open(vsix, "wb") as out:
            # The endpoint answers gzip-wrapped; a VSIX is a zip, so an unzipped body is kept as is.
            data = reply.read()
            if reply.headers.get("Content-Encoding", "").lower() == "gzip" or data[:2] == b"\x1f\x8b":
                import gzip
                data = gzip.decompress(data)
            out.write(data)
            _ext_install["bytes"] = len(data)
        if not zipfile.is_zipfile(vsix):
            raise RuntimeError("the download is not a VSIX (zip) file")
        _ext_install.update(state="installing")
        binary = _installed_engine()
        if not binary and shutil.which("openvscode-server"):
            binary = shutil.which("openvscode-server")
        if not binary:
            raise RuntimeError("no openvscode-server engine to install into")
        ext_dir = os.path.join(str(_ctx.data_dir), EXTENSIONS_DIR)
        os.makedirs(ext_dir, exist_ok=True)
        proc = subprocess.run([binary, "--extensions-dir", ext_dir, "--install-extension", vsix, "--force"],
                              capture_output=True, text=True, timeout=300, env=_engine_env())
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "install failed").strip()[-600:])
        _ext_install.update(state="done", id="%s.%s" % (publisher, name), vsix=vsix,
                            note="installed; reload the workbench window to activate it")
        _ctx.log.info("marketplace extension installed: %s.%s %s", publisher, name, version)
    except Exception as error:  # noqa: BLE001 — reported through the state
        _ext_install.update(state="error", error=str(error) or type(error).__name__)
        _ctx.log.warning("marketplace extension install failed: %s.%s: %s", publisher, name, error)


def _extensions_install(request):
    """POST extensions/install {"ref": "<marketplace item URL or publisher.name>"} — one at a time."""
    body = {}
    try:
        body = request.json() or {}
    except Exception:
        pass
    ref = _parse_marketplace_ref(body.get("ref"))
    if not ref:
        return (400, {"error": "give a marketplace.visualstudio.com item link (…?itemName=publisher.name) or publisher.name"})
    with _ext_install_lock:
        if _ext_install.get("state") in ("resolving", "downloading", "installing"):
            return (409, {"error": "an extension install is already running", "install": dict(_ext_install)})
        _ext_install.clear()
        _ext_install.update(state="resolving", id="%s.%s" % ref)
        threading.Thread(target=_install_marketplace_worker, args=ref, daemon=True).start()
    return {"started": True, "install": dict(_ext_install), "note": "poll GET extensions/install for progress"}


def _extensions_install_status(_request):
    return {"install": dict(_ext_install)}


# ---------------------------------------------------------- skill import

def _skills_fetch(url):
    """One https GET → bytes through the manifest-checked opener (api.github.com, codeload.github.com)."""
    with _open_checked(url, timeout=gallery.SKILL_FETCH_TIMEOUT) as reply:
        return reply.read(gallery.SKILL_TARBALL_MAX + 1)


def _skills_import(request):
    """POST skills/import {"url", "scope", "workspace"?} → {name, path} or {error}; see gallery.import_skill."""
    try:
        body = request.json() or {}
    except Exception:  # noqa: BLE001
        body = {}
    return gallery.import_skill(body, _skills_fetch, tmp_root=os.path.join(str(_ctx.data_dir), "skill-import"),
                                log=_ctx.log.info)


def _engines(_request):
    return _engines_report()


# ---------------------------------------------------------------- bridge

def _bridge_probe(request):
    """POST bridge/probe — the extension reports whether it reached the dashboard API; logged for the host side."""
    try:
        body = request.json() or {}
    except Exception:  # noqa: BLE001
        body = {}
    _ctx.log.info("bridge probe from the workbench: origin=%s status=%s error=%s",
                  body.get("origin"), body.get("status"), body.get("error"))
    _ctx.state["bridgeProbe"] = {"origin": body.get("origin"), "status": body.get("status"),
                                 "error": body.get("error"), "at": body.get("at")}
    return {"ok": True}


# ---------------------------------------------------------------- browse

BROWSE_LIMIT = 200
#: Names hidden from the picker unless the user types them: tool caches and VCS internals.
BROWSE_SKIP = frozenset({".git", ".hg", ".svn", "node_modules", "__pycache__", ".cache", ".venv", "venv"})


def _browse(request):
    """GET browse?path=<dir> — the directories inside `path` (default: home), for the folder picker.

    Read-only, same user as the gateway (the engine will open the folder with
    exactly these permissions anyway), dot-directories included but well-known
    caches skipped; `..` resolves through realpath so a picker can walk up.
    Also reports `suggestions`: recent workspaces (the engine's own list when it
    has one, else the last folders this mod opened) so the common case is one click.
    """
    values = (getattr(request, "query", None) or {}).get("path") or []
    raw = values[0] if isinstance(values, list) and values else (values if isinstance(values, str) else "")
    path = os.path.realpath(os.path.expanduser(str(raw or "~")))
    if not os.path.isdir(path):
        return (404, {"error": "not a directory: %s" % path, "path": path})
    entries = []
    truncated = False
    try:
        with os.scandir(path) as it:
            for entry in sorted(it, key=lambda e: e.name.lower()):
                if entry.name in BROWSE_SKIP:
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=True):
                        continue
                except OSError:
                    continue
                entries.append({"name": entry.name, "path": os.path.join(path, entry.name),
                                "hidden": entry.name.startswith(".")})
                if len(entries) >= BROWSE_LIMIT:
                    truncated = True
                    break
    except PermissionError:
        return (403, {"error": "permission denied: %s" % path, "path": path})
    parent = os.path.dirname(path) if path != "/" else None
    return {"path": path, "parent": parent, "entries": entries, "truncated": truncated,
            "suggestions": _recent_folders()}


GITDIFF_LIMIT = 36000  # chars; the host caps a context entry at 40000


def _gitdiff(request):
    """GET gitdiff?path=<dir> — `git status --short` plus the working-tree diff against HEAD.

    For the chat's "# Git Diff" context: the bridge runs in the browser and
    cannot spawn git, so the mod runs it here, read-only, as the gateway user
    (the same user the engine edits the tree as). Output is truncated to fit a
    host context entry and reports whether it was.
    """
    import subprocess
    values = (getattr(request, "query", None) or {}).get("path") or []
    raw = values[0] if isinstance(values, list) and values else (values if isinstance(values, str) else "")
    path = os.path.realpath(os.path.expanduser(str(raw or "")))
    if not raw or not os.path.isdir(path):
        return (404, {"error": "not a directory: %s" % path, "path": path})

    def run(args):
        try:
            done = subprocess.run(["git", "-C", path, "-P", *args], capture_output=True, text=True, timeout=20, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            return "", "git %s: %s" % (" ".join(args), error)
        return done.stdout, (done.stderr.strip() if done.returncode else "")

    status, err = run(["status", "--short", "--branch"])
    if err and "not a git repository" in err:
        return (409, {"error": "not a git repository: %s" % path, "path": path})
    diff, derr = run(["diff", "HEAD", "--stat", "--patch", "--no-color"])
    text = "$ git status --short --branch\n" + status + "\n$ git diff HEAD\n" + diff
    truncated = len(text) > GITDIFF_LIMIT
    if truncated:
        text = text[:GITDIFF_LIMIT] + "\n… (truncated)\n"
    return {"path": path, "text": text, "truncated": truncated, "error": err or derr or None}


def _recent_folders():
    """Folders the user opened before (mod memory + the engine's own recent list), newest first, existing only."""
    seen = []
    mine = _ctx.state.get("recentFolders") if _ctx is not None else None
    for folder in list(mine or []):
        if folder not in seen and os.path.isdir(folder):
            seen.append(folder)
    # openvscode-server keeps its recently-opened list in the user data dir's storage.json.
    for storage in (os.path.expanduser("~/.openvscode-server/data/User/globalStorage/storage.json"),):
        try:
            with open(storage, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
            raw = doc.get("history.recentlyOpenedPathsList", "")
            recent = json.loads(raw) if isinstance(raw, str) else (raw or {})
            for entry in recent.get("entries", []):
                uri = entry.get("folderUri") or ""
                if uri.startswith("file://"):
                    folder = urllib.parse.unquote(uri[len("file://"):])
                    if folder not in seen and os.path.isdir(folder):
                        seen.append(folder)
        except Exception:  # noqa: BLE001 — optional source
            pass
    return seen[:12]


def _remember_folder(folder):
    if _ctx is None:
        return
    recent = [f for f in list(_ctx.state.get("recentFolders") or []) if f != folder]
    _ctx.state["recentFolders"] = [folder] + recent[:11]


# ------------------------------------------------- same-origin proxy (raw route)

_HOP_HEADERS = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length",
    "content-encoding", "host",
})


def _engine_origin():
    """`http://127.0.0.1:<port>` of the running engine, or None."""
    state = _read_state()
    if not state:
        return None
    return "http://127.0.0.1:%d" % state["port"]


_LETTERPRESS_RE = re.compile(r"/media/letterpress-(dark|light|hcDark|hcLight)\.svg$")
_letterpress_cache = {}


def _fox_letterpress(variant):
    """The fox mark with the chat empty-state treatment, as the empty-editor watermark.

    Exactly what the chat webview does to the same art with CSS
    (``filter: grayscale(1)`` at low opacity): every palette fill mapped to its
    luminance grey, whole mark at 0.27 opacity, identical for all four theme
    variants. The greys keep the art's internal contrast, which the earlier
    single-grey outline lost.
    """
    cached = _letterpress_cache.get(variant)
    if cached is not None:
        return cached
    try:
        with open(os.path.join(_mod_dir(), "app", "ui", "art", "fox.svg"), "r", encoding="utf-8") as fh:
            svg = fh.read()
    except OSError:
        svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"/>'

    def _grey(match):
        rgb = match.group(1)
        r, g, b = (int(rgb[i:i + 2], 16) for i in (0, 2, 4))
        # CSS grayscale(1) luminance coefficients, applied to sRGB values as-is
        y = round(0.2126 * r + 0.7152 * g + 0.0722 * b)
        return 'fill="#%02x%02x%02x"' % (y, y, y)

    svg = re.sub(r'fill="#([0-9A-Fa-f]{6})"', _grey, svg)
    svg = re.sub(r"<defs>.*?</defs>", "", svg, flags=re.S)
    svg = svg.replace("<svg ", '<svg opacity="0.27" ', 1)
    body = svg.encode("utf-8")
    _letterpress_cache[variant] = body
    return body


#: The workbench settings key the endpoint is spliced in front of. serverBasePath
#: is engine-injected on every render, so it is a stable anchor.
_SETTINGS_ANCHOR = "&quot;serverBasePath&quot;"


def _inject_webview_endpoint(html, scheme, host):
    """Add ``webviewEndpoint`` to the workbench's settings meta, same-origin.

    The value must be an absolute URL (the client parses scheme+authority out
    of it); ``{{commit}}`` is left for the client to substitute. Idempotent: a
    document already carrying the key, or without the anchor, passes through
    unchanged.
    """
    marker = "&quot;webviewEndpoint&quot;"
    if marker in html or _SETTINGS_ANCHOR not in html or not host:
        return html
    endpoint = "%s://%s%s/stable-{{commit}}/static/out/vs/workbench/contrib/webview/browser/pre/" % (
        scheme, host, PROXY_BASE)
    return html.replace(_SETTINGS_ANCHOR, marker + ":&quot;" + endpoint + "&quot;," + _SETTINGS_ANCHOR, 1)


_WEB_CONFIG_RE = re.compile(r'(<meta id="vscode-workbench-web-configuration"[^>]*?data-settings=")([^"]*)(")')


def _inject_gallery(html):
    """Point the BROWSER's gallery client at the merged gallery.

    The Extensions view searches from the browser, and the browser's product
    configuration is baked into the web bundle at build time (Open VSX): the
    engine's product.json never reaches it, because openvscode-server 1.109
    serves ``productConfiguration: {}`` in the page. The workbench deep-merges
    that object over the baked product, so the page is the one place to say
    otherwise. Without this the merged gallery served only the engine's own
    (server-side) client and a Marketplace-only search in the view stayed
    empty — seen 2026-10-22 with "ikki". Idempotent; a page without the meta,
    or no gallery running, passes through unchanged.
    """
    service = _gallery["service"]
    if not service:
        return html
    match = _WEB_CONFIG_RE.search(html)
    if not match:
        return html
    try:
        config = json.loads(match.group(2).replace("&quot;", '"'))
    except ValueError:
        return html
    product = config.get("productConfiguration") or {}
    product["extensionsGallery"] = service.product_gallery()
    product["linkProtectionTrustedDomains"] = gallery.TRUSTED_DOMAINS
    config["productConfiguration"] = product
    # The engine's own encoding: JSON with the quotes entity-escaped, nothing else.
    encoded = json.dumps(config, separators=(",", ":")).replace('"', "&quot;")
    return html[:match.start(2)] + encoded + html[match.end(2):]


#: Dashboard colour scheme -> the workbench's stock theme of the same polarity.
#: Only the light/dark half is synced (the palettes differ by design); a theme
#: the user picked themselves is never touched — see the bridge's syncTheme.
SCHEME_THEMES = {"dark": "Default Dark Modern", "light": "Default Light Modern"}
THEME_FILE = "theme.json"


def _theme_path():
    return os.path.join(os.path.dirname(_state_path()), THEME_FILE)


def _read_scheme():
    """The dashboard scheme the App last reported ('dark' | 'light'), or None."""
    try:
        with open(_theme_path(), "r", encoding="utf-8") as fh:
            scheme = json.load(fh).get("scheme")
        return scheme if scheme in SCHEME_THEMES else None
    except Exception:
        return None


def _theme_get(_request):
    """GET theme — the dashboard scheme the App last reported, for the bridge's live sync."""
    return {"scheme": _read_scheme(), "themes": SCHEME_THEMES}


def _theme_set(request):
    """POST theme {scheme} — the App reports the dashboard's resolved light/dark (system already resolved)."""
    try:
        body = request.json() or {}
    except Exception:
        body = {}
    scheme = body.get("scheme") if isinstance(body, dict) else None
    if scheme not in SCHEME_THEMES:
        return (400, {"error": "scheme must be one of %s" % sorted(SCHEME_THEMES)})
    tmp = _theme_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"scheme": scheme, "at": time.time()}, fh)
    os.replace(tmp, _theme_path())
    return {"ok": True, "scheme": scheme, "theme": SCHEME_THEMES[scheme]}


def _inject_theme_default(html, scheme):
    """Make the workbench's DEFAULT colour theme match the dashboard's scheme.

    Spliced into the settings meta as ``configurationDefaults`` — a default,
    not a setting: a profile whose user picked a theme keeps it, and a stock
    profile paints in the dashboard's polarity from the first frame instead of
    flashing dark and switching once the bridge activates. Idempotent.
    """
    theme = SCHEME_THEMES.get(scheme or "")
    if not theme or "&quot;configurationDefaults&quot;" in html or _SETTINGS_ANCHOR not in html:
        return html
    block = "&quot;configurationDefaults&quot;:{&quot;workbench.colorTheme&quot;:&quot;" + theme + "&quot;},"
    return html.replace(_SETTINGS_ANCHOR, block + _SETTINGS_ANCHOR, 1)


#: Places the KiroCrew container right after the Explorer in the activity bar.
#: The order is CLIENT state (IndexedDB vscode-web-state-db-global / ItemTable /
#: workbench.activity.pinnedViewlets2), not a server setting, and the workbench
#: reads it once at boot and writes its in-memory copy back on every change —
#: so the only place a seed sticks is the served document's <head>, BEFORE the
#: workbench loads. (An extension-side write lands after the read and is
#: overwritten by the next save; that is what 0.8.2 shipped.) Seeds exactly
#: once per store, marked in the same store, so a later drag by the user is
#: respected. The engine's document carries no CSP.
#:
#: One store per VS Code PROFILE: the default profile's is
#: vscode-web-state-db-global, any other's is that plus "-<profile id>" (a
#: profile sharing UI state with the default — useDefaultFlags.globalState —
#: reads the default store). In the web workbench the profile list is owned by
#: the BROWSER, in two localStorage keys: "userDataProfiles" is the list
#: ([{location, name, icon, useDefaultFlags}], the id being the last segment
#: of location), "profileAssociations" maps workspaces to profiles
#: ({workspaces: {"<folder uri>": "<profile id>"}}). The engine's storage.json
#: is a mirror that also keeps every profile any browser ever made. The
#: profile for a load is picked from ?payload=[["profile","<name>"]] (the
#: workbench's own switch-profile reload), else the association of the folder
#: (?folder=/abs is vscode-remote://<host>/abs to the workbench), else the
#: default. The script makes the same choice from the same data, before the
#: workbench does; the server cannot (two browsers can each own a "vscode"
#: profile with different ids).
ACTIVITY_ORDER_MARK = "kirocrew-ide.activityOrderSeeded.v2"
ACTIVITY_ORDER_SCRIPT = """<script id="kirocrew-ide-order">
(function () {
  var OURS = "workbench.view.extension.kirocrew";
  var BUILTINS = ["workbench.view.explorer", "workbench.view.search", "workbench.view.scm",
                  "workbench.view.debug", "workbench.view.extensions"];
  var KEY = "workbench.activity.pinnedViewlets2";
  var MARK = "%s";
  var DB = "vscode-web-state-db-global";
  try {
    // Same choice the workbench makes at boot, from the same browser-owned list.
    var params = new URLSearchParams(location.search);
    var name = null;
    try {
      (JSON.parse(params.get("payload") || "[]") || []).forEach(function (pair) {
        if (Array.isArray(pair) && pair[0] === "profile") name = String(pair[1]);
      });
    } catch (e) { name = null; }
    var profiles = [];
    try { profiles = JSON.parse(localStorage.getItem("userDataProfiles") || "[]") || []; } catch (e) { profiles = []; }
    var assoc = {};
    try { assoc = JSON.parse(localStorage.getItem("profileAssociations") || "{}") || {}; } catch (e) { assoc = {}; }
    // A stored profile has no id field: it is the last segment of its location.
    var idOf = function (p) {
      var loc = p && p.location;
      var s = typeof loc === "string" ? loc : (loc && (loc.path || loc.external)) || "";
      return s.replace(/\\/+$/, "").split("/").pop() || null;
    };
    var chosen = null;
    if (name) {
      profiles.forEach(function (p) { if (p && p.name === name) chosen = p; });
    } else if (params.get("folder")) {
      var folder = params.get("folder").replace(/\\/+$/, "");
      var byId = {};
      profiles.forEach(function (p) { var pid = idOf(p); if (pid) byId[pid] = p; });
      Object.keys(assoc.workspaces || {}).forEach(function (key) {
        // Key is a URI string: strip scheme://authority, decode the path.
        var path = key, at = key.indexOf("://");
        if (at >= 0) { var rest = key.slice(at + 3), slash = rest.indexOf("/"); path = slash >= 0 ? rest.slice(slash) : ""; }
        try { path = decodeURIComponent(path); } catch (e) { /* keep raw */ }
        if (path.replace(/\\/+$/, "") === folder && byId[assoc.workspaces[key]]) chosen = byId[assoc.workspaces[key]];
      });
    }
    var id = idOf(chosen);
    if (id && !(chosen.useDefaultFlags && chosen.useDefaultFlags.globalState)) DB = DB + "-" + id;
  } catch (e) { DB = "vscode-web-state-db-global"; }
  try {
    var open = indexedDB.open(DB);
    // A fresh profile has no database yet: create the store exactly as the
    // workbench does (out-of-line keys), so the seed works on the FIRST boot
    // and the workbench simply finds its store already there.
    open.onupgradeneeded = function () {
      var db = open.result;
      if (!db.objectStoreNames.contains("ItemTable")) db.createObjectStore("ItemTable");
    };
    open.onsuccess = function () {
      var db = open.result;
      if (!db.objectStoreNames.contains("ItemTable")) { db.close(); return; }
      var tx = db.transaction("ItemTable", "readwrite");
      var store = tx.objectStore("ItemTable");
      var seen = store.get(MARK);
      seen.onsuccess = function () {
        if (seen.result) return;
        var get = store.get(KEY);
        get.onsuccess = function () {
          var entries = [];
          try { entries = JSON.parse(get.result || "[]"); } catch (e) { entries = []; }
          if (!Array.isArray(entries)) entries = [];
          var byId = {};
          entries.forEach(function (e) { if (e && e.id) byId[e.id] = e; });
          var order = 0;
          var out = [];
          var push = function (id) {
            var e = byId[id] || { id: id, pinned: true, visible: true };
            e.order = order++;
            out.push(e);
            delete byId[id];
          };
          push(BUILTINS[0]);        // Explorer first
          push(OURS);               // KiroCrew second
          BUILTINS.slice(1).forEach(push);
          Object.keys(byId).forEach(function (id) { var e = byId[id]; e.order = order++; out.push(e); });
          store.put(JSON.stringify(out), KEY);
          store.put("1", MARK);
        };
      };
      tx.oncomplete = function () { db.close(); };
    };
  } catch (e) { /* never break the workbench over a cosmetic order */ }
})();
</script>""" % ACTIVITY_ORDER_MARK


def _inject_activity_order(html):
    """Seed the activity-bar order in the root document's <head>. Idempotent."""
    if 'id="kirocrew-ide-order"' in html or "</head>" not in html:
        return html
    return html.replace("</head>", ACTIVITY_ORDER_SCRIPT + "</head>", 1)


#: The web workbench keeps the PROFILE LIST in the browser (localStorage
#: "userDataProfiles", per origin); the engine's storage.json is only a mirror.
#: So a profile the user imported in one client is gone from the picker in
#: another origin (browser vs desktop app, a new tunnel port) or after the
#: browser's storage is wiped (the desktop app's userData move on rename), while
#: its data sits intact under data/User/profiles/<id>/. This seed makes the list
#: origin-independent: the server reads the mirror, keeps the profiles whose
#: folder still exists (the mirror also holds ghosts of every re-creation), and
#: the browser merges those into its own list before the workbench boots —
#: adding only ids and names it does not already have, never removing. It runs
#: BEFORE the activity-order seed, which reads the same list synchronously.
#: Associations (folder -> profile) have their own record and seed, right below:
#: the browser's own entry for a folder always wins there too.
PROFILE_STORAGE_PATH = os.path.expanduser("~/.openvscode-server/data/User/globalStorage/storage.json")
PROFILE_DIRS_PATH = os.path.expanduser("~/.openvscode-server/data/User/profiles")
#: The browser service stores a profile's `location` as the JSON of a URI
#: (`{"$mid":1,"scheme":"vscode-userdata","path":"/User/profiles/<id>"}`:
#: `URI.toJSON`, revived by `$mid` on read). The server's storage.json keeps the
#: bare id instead, and until 0.30.6 the seed copied THAT shape into the browser
#: list. The engine's loader runs `extUri.dirname(location)` on every stored
#: entry and aborts the whole list at the first string ("Cannot read properties
#: of undefined (reading 'length') at dirname … at get profiles"); its own
#: "removing invalid stored profiles" pass fails on the same error, and the next
#: save writes the truncated list back. In a browser whose list the seed had
#: filled, the engine saw NO profiles: every folder booted into Default, the
#: picker was empty, and `userDataProfiles` ended up `[]` (2026-11-06, seen in
#: the user's console). The seed now writes the URI shape and repairs entries
#: already stored as strings or as objects without `$mid`.
PROFILE_LOCATION_SCHEME = "vscode-userdata"
PROFILE_LOCATION_DIR = "/User/profiles"
PROFILE_SEED_SCRIPT = """<script id="kirocrew-ide-profiles">
(function () {
  var MIRROR = %s;
  try {
    var KEY = "userDataProfiles", SCHEME = "%s", DIR = "%s";
    var list = [];
    try { list = JSON.parse(localStorage.getItem(KEY) || "[]") || []; } catch (e) { list = []; }
    if (!Array.isArray(list)) list = [];
    var idOf = function (p) {
      var loc = p && p.location;
      var s = typeof loc === "string" ? loc : (loc && (loc.path || loc.external)) || "";
      return s.replace(/\\/+$/, "").split("/").pop() || null;
    };
    // The shape the browser service writes (URI.toJSON): $mid 1 is what revives it on read.
    var locationOf = function (id) { return { $mid: 1, scheme: SCHEME, path: DIR + "/" + id }; };
    var changed = 0;
    // Repair what an earlier seed stored: a bare id, or a URI object without $mid (neither revives).
    list.forEach(function (p) {
      if (!p || typeof p !== "object") return;
      var loc = p.location, i = idOf(p);
      if (!i) return;
      if (typeof loc === "string") { p.location = locationOf(i); changed++; }
      else if (loc && typeof loc === "object" && loc.$mid !== 1) { p.location = { $mid: 1, scheme: loc.scheme || SCHEME, path: loc.path || (DIR + "/" + i) }; changed++; }
    });
    var ids = {}, names = {};
    list.forEach(function (p) { var i = idOf(p); if (i) ids[i] = true; if (p && p.name) names[p.name] = true; });
    MIRROR.forEach(function (p) {
      var i = idOf(p);
      if (!i || ids[i] || !p.name || names[p.name]) return;
      var entry = { location: locationOf(i), name: p.name };
      if (p.icon) entry.icon = p.icon;
      if (p.useDefaultFlags) entry.useDefaultFlags = p.useDefaultFlags;
      list.push(entry); ids[i] = true; names[p.name] = true; changed++;
    });
    if (changed) localStorage.setItem(KEY, JSON.stringify(list));
  } catch (e) { /* storage unavailable: the workbench boots with its own list */ }
})();
</script>"""


def _mirrored_profiles(storage_path=PROFILE_STORAGE_PATH, dirs_path=PROFILE_DIRS_PATH):
    """The engine's mirrored profile list, limited to profiles whose data folder exists.

    Each entry is the stored shape ({location, name, icon?, useDefaultFlags?})
    with the location reduced to the bare id, as the workbench stores it.
    """
    try:
        with open(storage_path, encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError):
        return []
    raw = doc.get("userDataProfiles") if isinstance(doc, dict) else None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    out = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        loc = entry.get("location")
        if isinstance(loc, dict):
            loc = loc.get("path") or loc.get("external") or ""
        pid = str(loc or "").rstrip("/").rsplit("/", 1)[-1]
        if not pid or not os.path.isdir(os.path.join(dirs_path, pid)):
            continue
        kept = {"location": pid, "name": str(entry["name"])}
        for key in ("icon", "useDefaultFlags"):
            if entry.get(key) is not None:
                kept[key] = entry[key]
        out.append(kept)
    return out


def _inject_profile_seed(html, profiles=None):
    """Merge the engine's mirrored profiles into the browser's list, in <head>. Idempotent."""
    if 'id="kirocrew-ide-profiles"' in html or "</head>" not in html:
        return html
    if profiles is None:
        profiles = _mirrored_profiles()
    # Injected even with nothing to add: the repair of entries an earlier seed
    # stored in the server's shape needs no mirror.
    # The list lands inside a <script>: keep "</" out of the JSON text.
    payload = json.dumps(profiles or [], separators=(",", ":")).replace("</", "<\\/")
    script = PROFILE_SEED_SCRIPT % (payload, PROFILE_LOCATION_SCHEME, PROFILE_LOCATION_DIR)
    return html.replace("</head>", script + "</head>", 1)


#: WHICH PROFILE A FOLDER OPENS IN is browser state too — localStorage
#: "profileAssociations", {workspaces: {"<folder uri>": "<profile id>"}} — and,
#: unlike the profile list, the browser never tells the server: the remote
#: profiles service forwards profile creation and removal only, so the engine's
#: mirror reads `workspaces: {}` whatever the user picked. The first time a
#: folder is opened from a new browser (or the desktop app after its storage
#: moved) it therefore boots into the Default profile. The mod keeps its own
#: record instead: the layer shares the dashboard origin with every workbench
#: document, so it reads the browser's map and POSTs it to
#: `profiles/associations` whenever a document changes it (and once at start);
#: the hook stores it keyed by FOLDER PATH; the seed below writes the record into
#: a browser's map before the workbench boots — only for folders that browser has
#: no entry for, so a choice made in this browser (an explicit switch back to
#: Default included: the workbench stores that as "__default__profile__") wins.
#:
#: The key's authority is the engine's: the proxy drops the browser's Host, so
#: the workbench's remoteAuthority is 127.0.0.1:<engine port>, and the workbench
#: compares association keys as whole URIs. An engine relaunch that lands on the
#: next free port orphaned every association made before it — the folder opened
#: in Default again, with the old choice still sitting in the map under the old
#: port. The seed heals that too: an entry this browser holds under another
#: authority, for a path with none under the current one, is copied over.
PROFILE_ASSOCIATIONS_FILE = "profile-associations.json"
DEFAULT_PROFILE_ID = "__default__profile__"
PROFILE_ASSOCIATIONS_MAX = 500
_PROFILE_ID_RE = re.compile(r"^-?[0-9a-f]{1,16}$")
PROFILE_ASSOCIATION_SEED_SCRIPT = """<script id="kirocrew-ide-associations">
(function () {
  var RECORD = %s;            // {"<abs folder path>": "<profile id>"} as the host recorded it
  var ENGINE_AUTHORITY = %s;  // "127.0.0.1:<port>": the engine's own address, a last-resort fallback only
  try {
    // The workbench keys a folder's association by the URI it builds from the page's
    // own address: vscode-remote://<location.host>/<folder> (openvscode's workbench.ts
    // uses window.location.host for the folder URI). NOT the configuration meta's
    // remoteAuthority: the proxy drops the browser's Host, so the engine writes its
    // own 127.0.0.1:<port> there, and a seed keyed on that (0.25.0 - 0.30.5) wrote
    // entries the workbench never read and, from 0.30.4, moved the real ones there
    // and pruned them: a folder switched to a profile booted into Default on the
    // next reload (2026-11-06, keys vscode-remote://localhost:5480/… vs meta
    // 127.0.0.1:35477).
    var authority = (typeof location !== "undefined" && location.host) || null;
    var cfgAuthority = !!authority;  // true: the authority is the one the workbench will use, so stale copies may be dropped
    if (!authority) {
      try {
        var meta = document.getElementById("vscode-workbench-web-configuration");
        var cfg = meta ? JSON.parse(meta.getAttribute("data-settings") || "{}") : null;
        authority = (cfg && typeof cfg.remoteAuthority === "string" && cfg.remoteAuthority) || null;
      } catch (e) { authority = null; }
    }
    authority = authority || ENGINE_AUTHORITY;
    if (!authority) return;
    var KEY = "profileAssociations";
    var assoc = {};
    try { assoc = JSON.parse(localStorage.getItem(KEY) || "{}") || {}; } catch (e) { assoc = {}; }
    if (typeof assoc !== "object" || Array.isArray(assoc)) assoc = {};
    var workspaces = assoc.workspaces && typeof assoc.workspaces === "object" && !Array.isArray(assoc.workspaces) ? assoc.workspaces : {};
    var profiles = [];
    try { profiles = JSON.parse(localStorage.getItem("userDataProfiles") || "[]") || []; } catch (e) { profiles = []; }
    var known = {};
    known["%s"] = true;  // the Default profile has no entry in the list
    (Array.isArray(profiles) ? profiles : []).forEach(function (p) {
      var loc = p && p.location, s = typeof loc === "string" ? loc : (loc && (loc.path || loc.external)) || "";
      var id = s.replace(/\\/+$/, "").split("/").pop();
      if (id) known[id] = true;
    });
    var pathOf = function (key) {
      var path = key, at = key.indexOf("://");
      if (at >= 0) { var rest = key.slice(at + 3), slash = rest.indexOf("/"); path = slash >= 0 ? rest.slice(slash) : ""; }
      try { path = decodeURIComponent(path); } catch (e) { /* keep raw */ }
      return path.replace(/\\/+$/, "") || (path ? "/" : "");
    };
    var authorityOf = function (key) {
      var at = key.indexOf("://");
      if (at < 0) return null;
      var rest = key.slice(at + 3), slash = rest.indexOf("/");
      return slash >= 0 ? rest.slice(0, slash) : rest;
    };
    var keyFor = function (path) { return "vscode-remote://" + authority + path.split("/").map(encodeURIComponent).join("/"); };
    var DEFAULT = "%s";
    var current = {}, elsewhere = {}, stale = {};  // path -> id under the current authority / under any other; path -> [keys] under others
    Object.keys(workspaces).forEach(function (key) {
      var path = pathOf(key);
      if (!path || typeof workspaces[key] !== "string") return;
      if (authorityOf(key) === authority) { current[path] = workspaces[key]; return; }
      // Several earlier ports: a real profile beats a Default (the workbench writes
      // Default itself on the first boot of a folder with no entry).
      if (!(path in elsewhere) || (elsewhere[path] === DEFAULT && workspaces[key] !== DEFAULT)) elsewhere[path] = workspaces[key];
      (stale[path] = stale[path] || []).push(key);
    });
    var added = 0;
    // A Default is never seeded and never defended: the workbench writes it itself on every
    // boot of a folder with no entry, so one is not a choice. A real profile — this browser's
    // own under another authority, or another client's as the host recorded it — replaces a
    // current Default; a real profile already current is left alone. (A folder switched back
    // to Default on purpose clears the host record through the layer's `cleared` report, so
    // the record does not bring the old profile back.)
    var put = function (path, id) {
      if (id === DEFAULT || !known[id] || path.charAt(0) !== "/") return;
      if (path in current && current[path] !== DEFAULT) return;
      workspaces[keyFor(path)] = id; current[path] = id; added++;
    };
    Object.keys(elsewhere).forEach(function (path) { put(path, elsewhere[path]); });  // this browser's choice, keyed with another authority
    Object.keys(RECORD).forEach(function (path) { put(path, RECORD[path]); });         // choices made in another client, recorded by the host
    // Once a path has its entry under the workbench's own authority, the copies under other
    // authorities (the 127.0.0.1:<port> keys earlier seeds wrote) are dead weight that would
    // come back on the next move: drop them. Only when the authority is the page's own
    // (location.host); the fallbacks are guesses, and a guess must not delete anything.
    var pruned = 0;
    if (cfgAuthority) Object.keys(stale).forEach(function (path) {
      if (!(path in current)) return;
      stale[path].forEach(function (key) { delete workspaces[key]; pruned++; });
    });
    if (added || pruned) { assoc.workspaces = workspaces; localStorage.setItem(KEY, JSON.stringify(assoc)); }
  } catch (e) { /* storage unavailable: the workbench boots as before */ }
})();
</script>"""


def _associations_path():
    return os.path.join(os.path.dirname(_state_path()), PROFILE_ASSOCIATIONS_FILE)


def _uri_path(key):
    """The decoded absolute path an association key names ('' if none).

    Keys are URI strings (vscode-remote://<authority>/<encoded path>); a bare
    absolute path is accepted too. Trailing slashes are dropped.
    """
    path = key
    at = key.find("://")
    if at >= 0:
        rest = key[at + 3:]
        slash = rest.find("/")
        path = rest[slash:] if slash >= 0 else ""
    try:
        path = urllib.parse.unquote(path)
    except Exception:  # noqa: BLE001
        pass
    path = path.rstrip("/") or ("/" if path.startswith("/") else "")
    return path if path.startswith("/") and "\x00" not in path else ""


def _uri_authority(key):
    at = key.find("://")
    if at < 0:
        return None
    rest = key[at + 3:]
    slash = rest.find("/")
    return rest[:slash] if slash >= 0 else rest


def _normalise_associations(workspaces, dirs_path=None, authority=None):
    """A browser's association map -> {abs folder path: profile id}.

    Drops keys that name no absolute path and ids that are not a profile on
    this host (the id must look like one and have its data folder). A Default
    entry is dropped too: the web workbench writes the profile it booted into
    for every folder on EVERY boot (web.main: `setProfileForWorkspace(workspace,
    profile)` right after choosing it), so a folder's first boot in any browser
    or under any engine port leaves `__default__profile__` behind, and that is
    indistinguishable from a user choosing Default. Recording it carried the
    auto-write to every other client (2026-11-05: the user's profile "gone" on
    every reload). One path under several authorities (an engine relaunch moved
    the port): the entry under `authority` wins, else the last.
    """
    dirs_path = dirs_path or PROFILE_DIRS_PATH
    out, pinned = {}, set()
    for key, pid in (workspaces or {}).items():
        if not isinstance(key, str) or not isinstance(pid, str) or len(key) > 2048:
            continue
        path = _uri_path(key)
        if not path:
            continue
        if pid == DEFAULT_PROFILE_ID or not (_PROFILE_ID_RE.match(pid) and os.path.isdir(os.path.join(dirs_path, pid))):
            continue
        key_authority = _uri_authority(key)
        if path in pinned and key_authority != authority:
            continue
        out[path] = pid
        if authority and key_authority == authority:
            pinned.add(path)
    return out


def _read_associations(path=None):
    """The host's record, {abs folder path: profile id}, or {} when absent or unreadable."""
    try:
        with open(path or _associations_path(), encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return {}
    raw = doc.get("workspaces") if isinstance(doc, dict) else None
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(raw, dict) else {}


def _record_associations(incoming, path=None, cleared=()):
    """Merge {folder path: profile id} into the host's record (upsert by path); drop `cleared` folders. Returns (record, changed)."""
    target = path or _associations_path()
    record = _read_associations(target)
    incoming = {k: v for k, v in incoming.items() if v != DEFAULT_PROFILE_ID and k not in set(cleared)}
    stale = [k for k, v in record.items() if v == DEFAULT_PROFILE_ID]  # written by versions before 0.30.5
    dropped = [k for k in cleared if k in record]
    changed = {k: v for k, v in incoming.items() if record.get(k) != v}
    if changed or stale or dropped:
        for k in stale + dropped:
            record.pop(k, None)
        record.update(incoming)
        if len(record) > PROFILE_ASSOCIATIONS_MAX:
            # Keep the newest: the ones just reported, then whatever fits.
            keep = dict(incoming)
            for k, v in record.items():
                if len(keep) >= PROFILE_ASSOCIATIONS_MAX:
                    break
                keep.setdefault(k, v)
            record = keep
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"workspaces": record, "at": time.time()}, fh, indent=1, sort_keys=True)
        os.replace(tmp, target)
    return record, len(changed)


def _recorded_associations(path=None, dirs_path=None):
    """The record as the seed ships it: workspaces that exist (a folder, or a .code-workspace file), profiles that still have their data folder; never a Default."""
    dirs_path = dirs_path or PROFILE_DIRS_PATH
    out = {}
    for folder, pid in _read_associations(path).items():
        if not os.path.exists(folder):
            continue
        if pid == DEFAULT_PROFILE_ID or not (_PROFILE_ID_RE.match(pid) and os.path.isdir(os.path.join(dirs_path, pid))):
            continue
        out[folder] = pid
    return out


def _engine_authority(state=None):
    """What the workbench served through the proxy sees as remoteAuthority: the engine's own host:port."""
    state = _read_state() if state is None else state
    port = state.get("port") if isinstance(state, dict) else None
    return "127.0.0.1:%s" % port if port else None


def _associations_get(_request):
    """GET profiles/associations — the host's folder -> profile record."""
    return {"workspaces": _read_associations(), "authority": _engine_authority()}


def _request_authority(request):
    """The authority the reporting browser's workbench keys its associations with: the dashboard host it used (location.host)."""
    headers = getattr(request, "headers", None) or {}
    host = None
    try:
        host = headers.get("Host") or headers.get("host")
    except Exception:  # noqa: BLE001
        host = None
    return host or _engine_authority()


def _associations_set(request):
    """POST profiles/associations {"workspaces": {"<folder uri>": "<profile id>"}, "cleared": ["<folder path>", …]}.

    A browser's map, merged by folder path. `cleared` names folders the layer saw go
    from a real profile to the Default profile in a live document — the one shape of
    Default that IS a choice (the workbench's own auto-write only ever goes from no
    entry to Default) — and those are dropped from the record so no seed brings the
    old profile back.
    """
    try:
        body = request.json() or {}
    except Exception:  # noqa: BLE001
        body = {}
    workspaces = body.get("workspaces") if isinstance(body, dict) else None
    if not isinstance(workspaces, dict):
        return (400, {"error": "workspaces must be an object of {\"<folder uri>\": \"<profile id>\"}"})
    if len(workspaces) > PROFILE_ASSOCIATIONS_MAX:
        return (400, {"error": "at most %d associations per report" % PROFILE_ASSOCIATIONS_MAX})
    cleared_raw = body.get("cleared") if isinstance(body, dict) else None
    cleared = []
    for item in (cleared_raw if isinstance(cleared_raw, list) else [])[:PROFILE_ASSOCIATIONS_MAX]:
        path = _uri_path(item) if isinstance(item, str) else ""
        if path:
            cleared.append(path)
    incoming = _normalise_associations(workspaces, authority=_request_authority(request))
    record, changed = _record_associations(incoming, cleared=cleared)
    return {"ok": True, "workspaces": record, "accepted": len(incoming), "changed": changed, "cleared": len(cleared)}


def _inject_association_seed(html, record=None, authority=None):
    """Write the host's folder -> profile record into the browser's map, in <head>. Idempotent.

    Runs after the profile-list seed (it validates ids against the merged list)
    and before the new-window-profile and activity-order seeds (both read the
    association). Injected even with an empty record: the port-migration part
    needs no record.
    """
    if 'id="kirocrew-ide-associations"' in html or "</head>" not in html:
        return html
    if record is None:
        record = _recorded_associations()
    if authority is None:
        authority = _engine_authority()
    payload = json.dumps(record, separators=(",", ":")).replace("</", "<\\/")
    auth = json.dumps(authority).replace("</", "<\\/")
    script = PROFILE_ASSOCIATION_SEED_SCRIPT % (payload, auth, DEFAULT_PROFILE_ID, DEFAULT_PROFILE_ID)
    return html.replace("</head>", script + "</head>", 1)


#: A PROFILE'S OWN SETTINGS are browser state as well, and the last piece that
#: did not follow the user. The web workbench keeps every user settings file in
#: the browser's IndexedDB user-data store (vscode-web-db / vscode-userdata-store,
#: per origin): the Default profile's /User/settings.json (it also carries
#: window.newWindowProfile, the "Use for New Windows" choice) and each
#: profile's /User/profiles/<id>/settings.json (workbench.colorTheme among
#: them), with keybindings.json beside each. The engine has no copy: a
#: profile's folder on the host holds extensions.json and nothing else. So when
#: the dashboard origin moves (Remote Crew hands the tunnel another loopback
#: port, the desktop app's storage is reset, another browser), the profile list
#: and the folder's profile arrive through the two seeds above, the profile
#: loads, and it loads EMPTY: the stock colour theme, and no default profile
#: for folders that have none of their own (2026-12-06: "cannot load the default
#: vsc profile", then "vsc loads but the colour theme fell back to default",
#: after the tunnel moved from localhost:7780 to localhost:7781).
#:
#: Same shape as the association record, one step further. The served document
#: reports this browser's copies to the host (POST profiles/userdata) and the
#: host keeps the newest report per file; every served document then carries the
#: record and writes a file into the browser's store in two cases only. The
#: browser has never held that file: it is seeded. Or the browser holds exactly
#: the text it last reconciled (nothing was edited there since) and the host's
#: copy has moved on: the host then holds a later edit made under another
#: origin, and that edit is adopted. Without the second case the ports a tunnel
#: rotates between would each keep their own ageing copy, and a theme picked
#: under one port would revert whenever the tunnel came back on another. A copy
#: that was edited in this browser, or that this browser held before it ever
#: reconciled, is never replaced, and a file removed in this browser is not
#: brought back. The
#: write is queued on the database before the workbench opens it (this script
#: runs in <head>; the workbench module runs after the document is parsed), and
#: IndexedDB serves requests on one store in order, so the workbench's first read
#: of its settings already finds the seeded file: no reload. (An origin's very
#: first document still paints the stock base colours until the workbench has
#: loaded the theme, as any first visit does: the workbench's cached copy of
#: the last theme is per origin too, and that one is not seeded.)
#:
#: What a browser reports is what it CHANGED, never merely what it holds: each
#: origin remembers (localStorage) a fingerprint of every file as of its last
#: reconcile, and reports a file when its text no longer matches that
#: fingerprint (an edit made in this browser), or when the host has no copy at
#: all. An origin that was left behind with an older copy therefore cannot
#: overwrite the record with it just by being opened again. Changes are seen
#: live through the workbench's own cross-window change channel
#: (BroadcastChannel "vscode.indexedDB.vscode-userdata.changes"), and once more
#: on every load and when the document is hidden.
USERDATA_FILE = "userdata.json"
USERDATA_KEY = "user_settings_follow"
USERDATA_ROUTE = "profiles/userdata"
USERDATA_API = "/api/apps/floofycrew/mods/kirocrew-ide/api/" + USERDATA_ROUTE
USERDATA_SYNC_KEY = "kirocrew-ide.userData.synced.v1"
USERDATA_PATH_PATTERN = r"^/User/(?:profiles/(-?[0-9a-f]{1,16})/)?(?:settings|keybindings)\.json$"
USERDATA_MAX_BYTES = 256 * 1024
USERDATA_MAX_FILES = 200
_USERDATA_PATH_RE = re.compile(USERDATA_PATH_PATTERN)
USERDATA_SEED_SCRIPT = """<script id="kirocrew-ide-userdata">
(function () {
  var known = %s;
  var API = %s;
  var SYNC = %s;
  var ALLOW = new RegExp(%s);
  var DB = "vscode-web-db", STORE = "vscode-userdata-store", LOCAL = "local:";
  try {
    var fingerprint = function (text) {
      var h = 5381;
      for (var i = 0; i < text.length; i++) h = ((h << 5) + h + text.charCodeAt(i)) | 0;
      return text.length + ":" + (h >>> 0).toString(16);
    };
    var readSync = function () {
      try { var o = JSON.parse(localStorage.getItem(SYNC) || "{}"); return o && typeof o === "object" && !Array.isArray(o) ? o : {}; } catch (e) { return {}; }
    };
    var writeSync = function (o) { try { localStorage.setItem(SYNC, JSON.stringify(o)); } catch (e) { return; } };
    var decode = function (raw) {
      try { return typeof raw === "string" ? raw : new TextDecoder().decode(raw); } catch (e) { return null; }
    };
    var has = function (o, k) { return Object.prototype.hasOwnProperty.call(o, k); };

    // Report what this browser changed (or holds when the host holds nothing).
    var decide = function (texts, done) {
      var synced = readSync(), send = {}, dirty = false;
      Object.keys(texts).forEach(function (path) {
        var mine = fingerprint(texts[path]), base = synced[path];
        if (!has(known, path)) {
          send[path] = texts[path];  // the host holds nothing for this file: this copy starts the record
        } else if (base === undefined) {
          // First sight of a file this browser already had while the host holds one too. Equal:
          // reconciled. Different: both stay as they are, and this text is remembered under the
          // LOCAL mark, which only serves to notice a later edit here. It never counts as
          // reconciled, so the seed above cannot take it for a copy that may be replaced.
          synced[path] = mine === fingerprint(known[path]) ? mine : LOCAL + mine; dirty = true;
        } else if (base !== mine && base !== LOCAL + mine) {
          send[path] = texts[path];  // edited in this browser since it was last seen
        }
      });
      if (dirty) writeSync(synced);
      if (!Object.keys(send).length) { done(); return; }
      var body = JSON.stringify({ files: send });
      fetch(API, { method: "POST", credentials: "same-origin", keepalive: body.length < 60000,
                   headers: { "Content-Type": "application/json" }, body: body })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (reply) {
          if (reply && reply.ok && Array.isArray(reply.accepted)) {
            var now = readSync();
            reply.accepted.forEach(function (path) {
              if (has(send, path)) { now[path] = fingerprint(send[path]); known[path] = send[path]; }
            });
            writeSync(now);
          }
          done();
        }, function () { done(); });
    };
    var busy = false, again = false;
    var reconcile = function () {
      if (busy) { again = true; return; }
      busy = true;
      var done = function () { busy = false; if (again) { again = false; reconcile(); } };
      var open;
      try { open = indexedDB.open(DB); } catch (e) { done(); return; }
      // Never create the database from here: only the seed below and the workbench do.
      open.onupgradeneeded = function () { try { open.transaction.abort(); } catch (e) { return; } };
      open.onerror = function () { done(); };
      open.onsuccess = function () {
        var db = open.result;
        db.onversionchange = function () { try { db.close(); } catch (e) { return; } };
        if (!db.objectStoreNames.contains(STORE)) { db.close(); done(); return; }
        var store;
        try { store = db.transaction(STORE, "readonly").objectStore(STORE); } catch (e) { db.close(); done(); return; }
        var keys = store.getAllKeys();
        keys.onerror = function () { db.close(); done(); };
        keys.onsuccess = function () {
          var paths = (keys.result || []).filter(function (k) { return typeof k === "string" && ALLOW.test(k); });
          var texts = {}, left = paths.length;
          var one = function () { left -= 1; if (left < 1) { db.close(); decide(texts, done); } };
          if (!left) { db.close(); done(); return; }
          paths.forEach(function (path) {
            var get = store.get(path);
            get.onsuccess = function () { var text = decode(get.result); if (text !== null) texts[path] = text; one(); };
            get.onerror = one;
          });
        };
      };
    };

    // Seed: a file the host holds and this browser lacks, written before the workbench opens the store.
    var open = indexedDB.open(DB);
    open.onupgradeneeded = function () {
      // No database on this origin yet (a first visit). Make the one store this script needs; the
      // workbench opens the database at its own, higher version and adds its other stores then.
      var db = open.result;
      if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE);
    };
    open.onsuccess = function () {
      var db = open.result;
      db.onversionchange = function () { try { db.close(); } catch (e) { return; } };
      if (!db.objectStoreNames.contains(STORE)) { db.close(); return; }
      var tx;
      try { tx = db.transaction(STORE, "readwrite"); } catch (e) { db.close(); return; }
      var store = tx.objectStore(STORE), synced = readSync(), touched = false;
      Object.keys(known).forEach(function (path) {
        if (!ALLOW.test(path) || typeof known[path] !== "string") return;
        var theirs = fingerprint(known[path]), base = synced[path];
        var held = store.get(path);
        held.onsuccess = function () {
          var write = false;
          if (held.result === undefined) {
            // No such file here. This browser never held one: seed it. It held one and the file
            // is gone: it was removed in this browser, and a removal is not undone.
            write = base === undefined;
          } else {
            var text = decode(held.result);
            if (text === null) return;
            var mine = fingerprint(text);
            if (mine === theirs) { if (base !== mine) { synced[path] = mine; touched = true; } return; }
            // A different copy here. It stays, unless it is exactly what this browser last
            // reconciled with the host (seeded, reported and accepted, or found equal) and
            // nothing was edited here since, while the host's copy has moved on: then the host
            // holds a later edit made under another origin, and it follows the user here. A
            // copy edited here is never replaced, and neither is one this browser held before
            // it ever agreed with the host: that one carries the LOCAL mark, which is not a
            // bare fingerprint and so never equals `mine`.
            write = base === mine;
          }
          if (!write) return;
          store.put(new TextEncoder().encode(known[path]), path);
          synced[path] = theirs;
          touched = true;
        };
      });
      tx.oncomplete = function () { db.close(); if (touched) writeSync(synced); reconcile(); };
      tx.onabort = function () { try { db.close(); } catch (e) { return; } };
    };

    var timer = null;
    var schedule = function () { if (timer) clearTimeout(timer); timer = setTimeout(function () { timer = null; reconcile(); }, 1500); };
    try { var channel = new BroadcastChannel("vscode.indexedDB.vscode-userdata.changes"); channel.onmessage = schedule; } catch (e) { timer = null; }
    document.addEventListener("visibilitychange", function () { if (document.visibilityState === "hidden") reconcile(); });
  } catch (e) { return; }  // never break the workbench over a mirror
})();
</script>"""


def _userdata_path():
    return os.path.join(os.path.dirname(_state_path()), USERDATA_FILE)


def _userdata_enabled():
    """The user_settings_follow switch (default on); false, off or no keeps settings where the browser put them, as before 0.38.13."""
    raw = _ctx.config.get(USERDATA_KEY) if _ctx is not None else None
    if raw is None:
        return True
    return str(raw).strip().lower() not in ("false", "off", "no", "disabled")


def _userdata_profile(path):
    """The profile id a user-data path belongs to ('' for the Default profile), or None when the path is not one we mirror."""
    match = _USERDATA_PATH_RE.match(path) if isinstance(path, str) else None
    if not match:
        return None
    return match.group(1) or ""


def _read_userdata(path=None):
    """The record: {"<user-data path>": {"text": str, "at": float, "from": str}}. Anything malformed reads as absent."""
    try:
        with open(path or _userdata_path(), "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception:  # noqa: BLE001
        return {}
    files = doc.get("files") if isinstance(doc, dict) else None
    out = {}
    for key, entry in (files.items() if isinstance(files, dict) else []):
        if _userdata_profile(key) is None or not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
            continue
        out[key] = {"text": entry["text"], "at": entry.get("at") or 0, "from": str(entry.get("from") or "")}
    return out


def _record_userdata(incoming, source="", path=None, dirs_path=None):
    """Merge a browser's report into the record. Returns (accepted paths, changed count).

    A path must be one of the mirrored files, its text a string within the size
    cap, and a profile's file must belong to a profile that has its data folder
    on this host. Identical text is accepted and changes nothing.
    """
    dirs_path = dirs_path or PROFILE_DIRS_PATH
    target = path or _userdata_path()
    record = _read_userdata(target)
    accepted, changed = [], 0
    for key in sorted(incoming.keys() if isinstance(incoming, dict) else []):
        text = incoming[key]
        pid = _userdata_profile(key)
        if pid is None or not isinstance(text, str):
            continue
        if len(text.encode("utf-8", "replace")) > USERDATA_MAX_BYTES:
            continue
        if pid and not os.path.isdir(os.path.join(dirs_path, pid)):
            continue
        if key not in record and len(record) >= USERDATA_MAX_FILES:
            continue
        accepted.append(key)
        if key in record and record[key]["text"] == text:
            continue
        record[key] = {"text": text, "at": time.time(), "from": source}
        changed += 1
    if changed:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = target + ".tmp"
        # Settings can hold whatever the user typed into them: owner-only, like the host's own state files.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"at": time.time(), "files": record}, fh)
        os.replace(tmp, target)
    return accepted, changed


def _recorded_userdata(path=None, dirs_path=None):
    """The record as the seed ships it: {path: text}, a profile's files only while the profile still has its data folder."""
    dirs_path = dirs_path or PROFILE_DIRS_PATH
    out = {}
    for key, entry in _read_userdata(path).items():
        pid = _userdata_profile(key)
        if pid and not os.path.isdir(os.path.join(dirs_path, pid)):
            continue
        out[key] = entry["text"]
    return out


def _userdata_get(_request):
    """GET profiles/userdata: what the host holds, without the texts (path, size, when and which origin reported it)."""
    files = [{"path": key, "bytes": len(entry["text"].encode("utf-8", "replace")), "at": entry["at"], "from": entry["from"]}
             for key, entry in sorted(_read_userdata().items())]
    return {"enabled": _userdata_enabled(), "files": files}


def _userdata_set(request):
    """POST profiles/userdata {"files": {"<user-data path>": "<text>"}}: the settings files a browser changed."""
    if not _userdata_enabled():
        return (409, {"error": "%s is off" % USERDATA_KEY})
    try:
        body = request.json() or {}
    except Exception:  # noqa: BLE001
        body = {}
    files = body.get("files") if isinstance(body, dict) else None
    if not isinstance(files, dict):
        return (400, {"error": "files must be an object of {\"<user-data path>\": \"<text>\"}"})
    if len(files) > USERDATA_MAX_FILES:
        return (400, {"error": "at most %d files per report" % USERDATA_MAX_FILES})
    accepted, changed = _record_userdata(files, source=_request_authority(request) or "")
    return {"ok": True, "accepted": accepted, "changed": changed}


def _script_json(value):
    """JSON for the body of an inline <script>: no "<" survives, so no text can end the element or open a comment."""
    return json.dumps(value, separators=(",", ":")).replace("<", "\\u003c")


def _inject_userdata_seed(html, files=None):
    """Seed the host's copy of the user settings files a browser lacks, and report the ones it changes. Idempotent.

    Injected before the new-window-profile seed: that one reads the Default
    profile's settings from the same store, and requests on a store are served
    in order, so it reads what this one wrote.
    """
    if 'id="kirocrew-ide-userdata"' in html or "</head>" not in html:
        return html
    if files is None:
        if not _userdata_enabled():
            return html
        files = _recorded_userdata()
    script = USERDATA_SEED_SCRIPT % (_script_json(files), _script_json(USERDATA_API), _script_json(USERDATA_SYNC_KEY),
                                     _script_json(USERDATA_PATH_PATTERN))
    return html.replace("</head>", script + "</head>", 1)


#: The profile a workspace opens in. The web workbench decides it from the URL
#: (?payload=[["profile","<name>"]], its own switch-profile reload), else from
#: the folder's association, else it is the Default profile — and nothing
#: else. The Profiles editor's "Use for New Windows" toggle writes the SETTING
#: `window.newWindowProfile` (the desktop's main process reads it when it
#: opens a window), which the web boot never consults; so a profile marked as
#: the default for new windows was ignored by every folder opened from the
#: mod. This seed reads that setting the way the workbench stores it in a web
#: client — the Default profile's `/User/settings.json` in the browser's own
#: IndexedDB user-data store (vscode-web-db / vscode-userdata-store; there is
#: no settings.json on the server) — and, for a folder with no explicit profile,
#: rewrites the URL to the payload form the workbench already understands,
#: synchronously, before the (deferred) workbench module reads location.href.
#: IndexedDB is asynchronous, so the setting is cached in localStorage
#: ("kirocrew-ide.newWindowProfile") on every load: the first load after the
#: toggle (or after the cache went stale) finishes its read and, when the answer
#: differs from the profile the page is booting into, replaces the location once
#: — one early reload, then never again for that setting. A name no profile in
#: the browser's list carries (two clients can disagree) is left alone; the
#: workbench falls back to Default as before.
NEW_WINDOW_PROFILE_KEY = "kirocrew-ide.newWindowProfile"
NEW_WINDOW_PROFILE_SCRIPT = """<script id="kirocrew-ide-new-window-profile">
(function () {
  var KEY = "%s";
  try {
    var url = new URL(location.href);
    var params = url.searchParams;
    var folder = params.get("folder") || params.get("workspace");
    if (!folder) return;
    var payload = [];
    try { payload = JSON.parse(params.get("payload") || "[]") || []; } catch (e) { payload = []; }
    if (!Array.isArray(payload)) payload = [];
    var explicit = payload.some(function (pair) { return Array.isArray(pair) && pair[0] === "profile"; });
    if (explicit) return;
    var profiles = [], assoc = {};
    try { profiles = JSON.parse(localStorage.getItem("userDataProfiles") || "[]") || []; } catch (e) { profiles = []; }
    try { assoc = JSON.parse(localStorage.getItem("profileAssociations") || "{}") || {}; } catch (e) { assoc = {}; }
    var want = folder.replace(/\\/+$/, "");
    // A folder associated with a REAL profile keeps it. One associated with the Default
    // profile does not count as chosen: the web workbench writes "__default__profile__"
    // itself on every boot of a folder that has no entry (web.main's setProfileForWorkspace),
    // so that entry says nothing about what the user wanted and, honoured, it switched every
    // folder off "Use for New Windows" after its first boot (2026-11-05). The one casualty: a
    // folder switched back to Default on purpose while the setting names a profile boots into
    // that profile again; clear the setting to keep a folder in Default.
    var wsmap = (assoc && assoc.workspaces) || {};
    var associated = Object.keys(wsmap).some(function (key) {
      var path = key, at = key.indexOf("://");
      if (at >= 0) { var rest = key.slice(at + 3), slash = rest.indexOf("/"); path = slash >= 0 ? rest.slice(slash) : ""; }
      try { path = decodeURIComponent(path); } catch (e) { /* keep raw */ }
      return path.replace(/\\/+$/, "") === want && wsmap[key] !== "__default__profile__";
    });
    if (associated) return;  // the user chose a profile for this folder: that wins
    var known = function (name) { return !!name && profiles.some(function (p) { return p && p.name === name; }); };
    var withProfile = function (name) {
      var u = new URL(location.href);
      u.searchParams.set("payload", JSON.stringify(payload.concat([["profile", name]])));
      return u.toString();
    };
    var cached = localStorage.getItem(KEY) || "";
    var booting = "";  // the profile this document will boot into after this script
    if (known(cached)) { history.replaceState(history.state, "", withProfile(cached)); booting = cached; }
    // Refresh the cache from the Default profile's settings in the browser's user-data store.
    var open = indexedDB.open("vscode-web-db");
    open.onsuccess = function () {
      var db = open.result;
      try {
        if (!db.objectStoreNames.contains("vscode-userdata-store")) { db.close(); return; }
        var store = db.transaction("vscode-userdata-store", "readonly").objectStore("vscode-userdata-store");
        var keys = store.getAllKeys();
        keys.onsuccess = function () {
          var key = (keys.result || []).filter(function (k) { return typeof k === "string" && /^\\/User\\/settings\\.json$/.test(k); })[0];
          if (!key) { settle(""); return; }
          var get = store.get(key);
          get.onsuccess = function () {
            var raw = get.result, text = "";
            try { text = typeof raw === "string" ? raw : new TextDecoder().decode(raw); } catch (e) { text = ""; }
            // settings.json is JSONC: pick the one key out without parsing the whole file.
            var m = /"window\\.newWindowProfile"\\s*:\\s*(?:"((?:[^"\\\\]|\\\\.)*)"|null)/.exec(text);
            settle(m && m[1] ? m[1] : "");
          };
          get.onerror = function () { settle(null); };
        };
        keys.onerror = function () { settle(null); };
      } catch (e) { settle(null); }
      function settle(name) {
        try { db.close(); } catch (e) { /* closed */ }
        if (name === null) return;  // could not read: keep the cache as it was
        if (name) localStorage.setItem(KEY, name); else localStorage.removeItem(KEY);
        var target = known(name) ? name : "";
        if (target === booting) return;
        // The setting disagrees with what this page booted into: boot again, once, the right way.
        location.replace(target ? withProfile(target) : (function () { var u = new URL(location.href); if (payload.length) u.searchParams.set("payload", JSON.stringify(payload)); else u.searchParams.delete("payload"); return u.toString(); })());
      }
    };
    open.onerror = function () { /* no store yet (first visit): nothing to read */ };
  } catch (e) { /* never break the workbench over the profile choice */ }
})();
</script>""" % NEW_WINDOW_PROFILE_KEY


def _inject_new_window_profile(html):
    """Honour the Profiles editor's "Use for New Windows" choice for folders opened here. Idempotent."""
    if 'id="kirocrew-ide-new-window-profile"' in html or "</head>" not in html:
        return html
    return html.replace("</head>", NEW_WINDOW_PROFILE_SCRIPT + "</head>", 1)


#: The command centre (the title bar's search pill) is sized by ONE stock rule in
#: the engine's workbench.css: width 38vw, max-width 600px. Docked in the
#: dashboard, and beside the layer's own bar in fullscreen, that is a lot of
#: title bar for a box that shows "Search <folder>", so the served page carries
#: a style that scales it (default: half). Same selector as the stock rule and
#: later in the document, so it wins by source order; the layer measures
#: .titlebar-center live, so its bar grows into the freed room by itself. The
#: scale is a mod config key (COMMAND_CENTER_SCALE_KEY): 1 restores the stock
#: width, anything below 0.25 is treated as 0.25 (the pill still needs to be a
#: target). Nothing else of the chrome is touched.
COMMAND_CENTER_SCALE_KEY = "command_center_scale"
COMMAND_CENTER_SCALE_DEFAULT = 0.5
COMMAND_CENTER_SCALE_MIN = 0.25
COMMAND_CENTER_STOCK_VW = 38
COMMAND_CENTER_STOCK_MAX_PX = 600
CHROME_STYLE = """<style id="kirocrew-ide-chrome">
.monaco-workbench .part.titlebar>.titlebar-container>.titlebar-center>.window-title>.command-center .action-item.command-center-center{width:%svw;max-width:%spx}
</style>"""


def _command_center_scale():
    """The configured command-centre scale, clamped to [COMMAND_CENTER_SCALE_MIN, 1]."""
    raw = _ctx.config.get(COMMAND_CENTER_SCALE_KEY) if _ctx else None
    if raw is None:
        return COMMAND_CENTER_SCALE_DEFAULT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return COMMAND_CENTER_SCALE_DEFAULT
    if value != value:  # NaN
        return COMMAND_CENTER_SCALE_DEFAULT
    return min(1.0, max(COMMAND_CENTER_SCALE_MIN, value))


def _chrome_style(scale=None):
    """The <style> block for the given scale (None = configured); '' at stock width."""
    scale = _command_center_scale() if scale is None else scale
    if scale >= 1.0:
        return ""
    vw = ("%.4g" % (COMMAND_CENTER_STOCK_VW * scale)).rstrip("0").rstrip(".")
    px = int(round(COMMAND_CENTER_STOCK_MAX_PX * scale))
    return CHROME_STYLE % (vw, px)


def _inject_chrome_style(html):
    """Scale the command centre in the served workbench page. Idempotent; stock width = no-op."""
    if 'id="kirocrew-ide-chrome"' in html or "</head>" not in html:
        return html
    style = _chrome_style()
    if not style:
        return html
    return html.replace("</head>", style + "</head>", 1)


#: Where the quick input (the command palette, every quick pick) opens. Stock
#: VS Code puts it OVER the title bar whenever the command centre is on
#: (layout.ts computeContainerOffset: quickPickTop = 6), where it hides the
#: search pill — and, in this mod, collides with the layer's own bar (◁ KiroCrew
#: | host | IDE · folder), which the bar's folder name reaches when it is long
#: enough: the palette's 600px box starts 300px left of the window's centre,
#: the chip ends wherever the name does, and the chip (the layer sits above the
#: workbench document) paints over the palette's first characters. Since 1.9x
#: the quick input is DRAGGABLE with two snap positions, top and "center" (25%
#: of the window's height, horizontally centred; `workbench.action.
#: alignQuickInputCenter`), and the position is browser state: APPLICATION-
#: scope storage key `workbench.quickInput.viewState` = `{top, left, done}` as
#: fractions of the container, in IndexedDB vscode-web-state-db-global /
#: ItemTable, read once at boot (QuickInputController.fb). So the served page
#: seeds the centre position exactly as "Align Quick Input Center" stores it —
#: once per browser (a mark in the same store), and only when the browser has
#: no entry of its own: a position the user dragged to, or a double-click reset
#: (stored as `{"done":true}` with no top/left), is never overwritten. The mod
#: config key QUICK_INPUT_POSITION_KEY: `center` (default) or `top` (stock, no
#: seed). The user can still drag it anywhere; the seed is only the default.
QUICK_INPUT_POSITION_KEY = "quick_input_position"
QUICK_INPUT_POSITIONS = ("center", "top")
QUICK_INPUT_POSITION_DEFAULT = "center"
QUICK_INPUT_VIEW_STATE_KEY = "workbench.quickInput.viewState"
QUICK_INPUT_CENTER_STATE = {"top": 0.25, "left": 0.5, "done": True}
QUICK_INPUT_SEED_MARK = "kirocrew-ide.quickInputCentered.v1"
QUICK_INPUT_SEED_SCRIPT = """<script id="kirocrew-ide-quick-input">
(function () {
  var KEY = "%s";
  var MARK = "%s";
  var STATE = %s;
  try {
    // APPLICATION-scope state lives in the default store whatever the profile.
    var open = indexedDB.open("vscode-web-state-db-global");
    open.onupgradeneeded = function () {
      var db = open.result;
      if (!db.objectStoreNames.contains("ItemTable")) db.createObjectStore("ItemTable");
    };
    open.onsuccess = function () {
      var db = open.result;
      if (!db.objectStoreNames.contains("ItemTable")) { db.close(); return; }
      var tx = db.transaction("ItemTable", "readwrite");
      var store = tx.objectStore("ItemTable");
      var seen = store.get(MARK);
      seen.onsuccess = function () {
        if (seen.result) return;
        var get = store.get(KEY);
        get.onsuccess = function () {
          // The browser's own entry (a drag, an alignment, a reset) wins; only a browser
          // that never positioned the quick input gets the centre.
          if (get.result === undefined || get.result === null) store.put(STATE, KEY);
          store.put("1", MARK);
        };
      };
      tx.oncomplete = function () { db.close(); };
    };
  } catch (e) { /* never break the workbench over where a palette opens */ }
})();
</script>""" % (QUICK_INPUT_VIEW_STATE_KEY, QUICK_INPUT_SEED_MARK, json.dumps(json.dumps(QUICK_INPUT_CENTER_STATE)))


def _quick_input_position():
    """The configured quick-input position: one of QUICK_INPUT_POSITIONS (default center)."""
    raw = _ctx.config.get(QUICK_INPUT_POSITION_KEY) if _ctx else None
    value = str(raw).strip().lower() if isinstance(raw, str) else ""
    return value if value in QUICK_INPUT_POSITIONS else QUICK_INPUT_POSITION_DEFAULT


def _inject_quick_input_seed(html, position=None):
    """Seed the quick input's centre position in the served page's <head>. Idempotent; `top` = no-op."""
    if 'id="kirocrew-ide-quick-input"' in html or "</head>" not in html:
        return html
    if (position or _quick_input_position()) != "center":
        return html
    return html.replace("</head>", QUICK_INPUT_SEED_SCRIPT + "</head>", 1)


#: Terminal paste inside the KiroCrew desktop app. The web workbench pastes
#: into the terminal through `navigator.clipboard.readText()` (the
#: `workbench.action.terminal.paste` command on ⌘/Ctrl+V, registered only when
#: that API exists: `BrowserFeatures.clipboard.readText`), while the editor
#: takes the browser's native paste event and needs no permission. The desktop
#: app is Electron, and its permission handler grants `clipboard-sanitized-write`
#: but denies `clipboard-read` to the dashboard on purpose (KiroCrew
#: `website/electron/permission-handler.js`: "clipboard-read is not granted";
#: its tests assert "still DENIES clipboard READ to the dashboard"), so in the
#: desktop app every terminal paste raised the workbench's sticky "Unable to read
#: from the browser's clipboard" error while the editor pasted fine
#: (2026-12-03). The served page therefore removes `readText` from the
#: Clipboard prototype BEFORE the workbench boots when the page runs in an
#: Electron shell (the user agent carries `Electron/<version>`; Chrome's never
#: does): the workbench then takes the route it takes in Firefox and in
#: insecure contexts — no paste command, ⌘/Ctrl+V falls through to xterm's
#: textarea, the native paste event lands in the terminal. The terminal's
#: right-click Paste turns into VS Code's own hint ("try ⌘+V"), and the
#: clipboard-read calls that failed before (an extension's
#: `env.clipboard.readText`) still fail: nothing that worked is lost. Mod config
#: TERMINAL_PASTE_KEY: `auto` (default: Electron shells), `on` (every browser),
#: `off`. Revisit when the desktop app grants clipboard-read.
TERMINAL_PASTE_KEY = "terminal_native_paste"
TERMINAL_PASTE_MODES = ("auto", "on", "off")
TERMINAL_PASTE_DEFAULT = "auto"
TERMINAL_PASTE_SCRIPT = """<script id="kirocrew-ide-clipboard">
(function () {
  var MODE = "%s";
  try {
    var electron = /\\bElectron\\//.test(String(navigator.userAgent || ""));
    if (MODE === "off" || (MODE === "auto" && !electron)) return;
    // The method lives on the interface prototype (configurable, like every WebIDL
    // operation); without it BrowserFeatures.clipboard.readText is false and the
    // workbench registers no terminal paste command, so the keystroke reaches xterm.
    var proto = typeof Clipboard === "function" ? Clipboard.prototype : null;
    if (proto && typeof proto.readText === "function") delete proto.readText;
    if (navigator.clipboard && Object.prototype.hasOwnProperty.call(navigator.clipboard, "readText")) delete navigator.clipboard.readText;
  } catch (e) { /* never break the workbench over a paste shortcut */ }
})();
</script>"""


def _terminal_paste_mode():
    """The configured terminal-paste mode: one of TERMINAL_PASTE_MODES (default auto)."""
    raw = _ctx.config.get(TERMINAL_PASTE_KEY) if _ctx else None
    value = str(raw).strip().lower() if isinstance(raw, str) else ""
    return value if value in TERMINAL_PASTE_MODES else TERMINAL_PASTE_DEFAULT


def _inject_terminal_paste(html, mode=None):
    """Hide the Clipboard read API in an Electron shell so the terminal pastes natively. Idempotent; `off` = no-op."""
    if 'id="kirocrew-ide-clipboard"' in html or "</head>" not in html:
        return html
    mode = mode or _terminal_paste_mode()
    if mode == "off":
        return html
    return html.replace("</head>", (TERMINAL_PASTE_SCRIPT % mode) + "</head>", 1)


#: The side-bar sections (Specs, Steering, Skills, ... and every other view) are
#: VS Code panes in one split view. A pane's body has a stock minimum of 120px
#: (`Pane` in vs/base/browser/ui/splitview/paneview), so a section can never be
#: dragged shorter than 142px with its header, and in a side bar too short for
#: every section to have that much, every section sits AT its minimum: no
#: neighbour can give, so VS Code disables every sash (no hover handle, no
#: drag) until a section is collapsed. That is what a user sees as "the
#: sections cannot be resized". The stock minimum is a constructor default in
#: the workbench bundle, out of reach of an extension, so the proxy serves the
#: bundle with that one literal rewritten: `typeof e.minimumBodySize=="number"
#: ?e.minimumBodySize:this.z===1?200:120` -> the configured minimum (default 22,
#: one tree row; the horizontal 200, the panel's, is untouched). The rewritten
#: bundle is cached in memory per engine build; the served page's script URL
#: carries the value as a query (`?kide-pane=22`), so a browser holding the
#: stock copy (the engine serves it with max-age one year) fetches ours, and a
#: changed value is a new URL. PANE_MIN_BODY_KEY is a mod config key: 120 (the
#: stock value) turns the rewrite off, out-of-range values clamp to [0, 120].
#: An engine whose bundle no longer has the literal is served untouched and
#: logged once.
PANE_MIN_BODY_KEY = "pane_min_body_px"
PANE_MIN_BODY_DEFAULT = 22
PANE_MIN_BODY_STOCK = 120
_WORKBENCH_JS_SUFFIX = "/out/vs/code/browser/workbench/workbench.js"
_PANE_MIN_RE = re.compile(r'(typeof (\w+)\.minimumBodySize=="number"\?\2\.minimumBodySize:this\.\w+===1\?200:)120\b')
_PANE_MIN_QUERY = "kide-pane="
_bundle_cache = {}  # (path, min) -> (bytes, content-type, cache-control): the rewritten bundle per engine build
_bundle_unmatched = set()  # bundle paths whose text had no Pane minimum to rewrite (logged once each)


def _pane_min_body():
    """The configured pane minimum body size in px, clamped to [0, PANE_MIN_BODY_STOCK]."""
    raw = _ctx.config.get(PANE_MIN_BODY_KEY) if _ctx else None
    if raw is None:
        return PANE_MIN_BODY_DEFAULT
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return PANE_MIN_BODY_DEFAULT
    return min(PANE_MIN_BODY_STOCK, max(0, value))


def _rewrite_pane_min(js, minimum):
    """(bundle text with Pane's vertical minimum body size set to `minimum`, matched?)."""
    out, count = _PANE_MIN_RE.subn(lambda m: m.group(1) + str(minimum), js, count=1)
    return out, count == 1


#: The sash's lit hover line. VS Code derives it from `workbench.sash.size`:
#: the grab strip is clamp(size, 4, 20) and the line that lights up on hover is
#: clamp(size, 1, 8), so the 8px strip served here (MACHINE_SETTINGS) lights up
#: as an 8px bar, which reads as a thick divider. Kiro IDE's line stays thin.
#: The ceiling of that second clamp is rewritten to SASH_HOVER_PX so the strip
#: keeps its easy-to-catch 8px while the visible line is 2px (the stock look at
#: the stock 4px size is a 4px line; 2px matches the editor's own group sashes).
SASH_HOVER_PX = 2
_SASH_HOVER_RE = re.compile(r'(getValue\("workbench\.sash\.size"\),\w+=\w+\(\w+,4,20\),\w+=\w+\(\w+,1,)8\)')
_SASH_HOVER_QUERY = "kide-sash="
_sash_unmatched = set()


def _rewrite_sash_hover(js, px=SASH_HOVER_PX):
    """(bundle text with the sash hover line capped at `px`, matched?)."""
    out, count = _SASH_HOVER_RE.subn(lambda m: m.group(1) + str(px) + ")", js, count=1)
    return out, count == 1


def _inject_pane_min_query(html, minimum=None):
    """Version the workbench bundle's script URL with the values it is rewritten for.

    Both rewrites live in that one bundle (the Pane minimum and the sash hover
    line), and the engine serves it with a year's max-age, so the URL has to
    name every value a browser's cached copy could disagree with: a changed
    pane minimum or a changed hover width is a new URL. No bundle tag (or a
    query already there) leaves the page alone.
    """
    minimum = _pane_min_body() if minimum is None else minimum
    if _PANE_MIN_QUERY in html:
        return html
    needle = _WORKBENCH_JS_SUFFIX + '"'
    if needle not in html:
        return html
    query = "%s%d&%s%d" % (_PANE_MIN_QUERY, minimum, _SASH_HOVER_QUERY, SASH_HOVER_PX)
    return html.replace(needle, _WORKBENCH_JS_SUFFIX + "?" + query + '"', 1)


async def _serve_workbench_bundle(request, target, headers, minimum):
    """The workbench bundle with the pane minimum and sash hover line rewritten, from the per-build cache or fetched whole once."""
    import aiohttp
    from aiohttp import web
    key = (request.path, minimum)
    hit = _bundle_cache.get(key)
    if hit is None:
        session = aiohttp.ClientSession()
        try:
            upstream = await session.get(target, headers=headers, allow_redirects=False)
            status = upstream.status
            ctype = upstream.headers.get("Content-Type", "text/javascript")
            cache = upstream.headers.get("Cache-Control", "no-cache")
            text = await upstream.text()
        except Exception as error:  # noqa: BLE001
            await session.close()
            return web.Response(status=502, content_type="text/plain", text="KiroCrew IDE proxy: %s" % error)
        await session.close()
        if status != 200:
            _log_proxied(request.method, request.path, status, note="workbench-js")
            return web.Response(status=status, text=text, content_type=ctype.split(";")[0].strip() or "text/javascript")
        text, matched = _rewrite_pane_min(text, minimum)
        if not matched and request.path not in _bundle_unmatched:
            _bundle_unmatched.add(request.path)
            if _ctx is not None:
                _ctx.log.warning("workbench bundle %s has no Pane minimum to rewrite; sections keep the stock %dpx minimum",
                                 request.path, PANE_MIN_BODY_STOCK)
        text, sash_matched = _rewrite_sash_hover(text)
        if not sash_matched and request.path not in _sash_unmatched:
            _sash_unmatched.add(request.path)
            if _ctx is not None:
                _ctx.log.warning("workbench bundle %s has no sash hover clamp to rewrite; the hover line keeps the stock width", request.path)
        hit = (text.encode("utf-8"), ctype.split(";")[0].strip() or "text/javascript", cache)
        _bundle_cache.clear()  # one engine build at a time; a relaunch on a new build drops the old copy
        _bundle_cache[key] = hit
    body, ctype, cache = hit
    _log_proxied(request.method, request.path, 200, note="workbench-js pane-min=%d sash-hover=%d" % (minimum, SASH_HOVER_PX))
    return web.Response(status=200, body=body, content_type=ctype, charset="utf-8",
                        headers={"Cache-Control": cache})


#: The webview host page, served same-origin once _inject_webview_endpoint is in
#: effect. Its parent-origin validation only knows the hashed-subdomain scheme.
_PRE_INDEX_SUFFIX = "/static/out/vs/workbench/contrib/webview/browser/pre/index.html"

_PRE_GUARD_OLD = "if (hostname === parentOriginHash || hostname.startsWith(parentOriginHash + '.')) {"
_PRE_GUARD_NEW = "if (parentOrigin === location.origin || " \
                 "hostname === parentOriginHash || hostname.startsWith(parentOriginHash + '.')) {"

#: The webview host registers its service worker as a MODULE worker. Per the
#: Service Worker spec a module worker's main-script fetch is made with
#: credentials mode "omit", and Chromium (so the KiroCrew desktop app) does
#: exactly that: the request for service-worker.js carries NO cookie. Behind
#: the dashboard, a cookie-less GET on a non-API path is answered with the SPA
#: shell (200, text/html), and the browser reports "Could not register service
#: worker: ... unsupported MIME type ('text/html')" — every webview blank. A
#: CLASSIC registration fetches the script with same-origin credentials, so the
#: session cookie rides along and the proxy serves the real script. The engine's
#: worker uses no module syntax (upstream's own version-mismatch fallback
#: already re-registers it classic), so nothing else changes.
_PRE_REGISTER_OLD = "navigator.serviceWorker.register(swPath, { type: 'module' })"
_PRE_REGISTER_NEW = "navigator.serviceWorker.register(swPath)"


_PRE_SCRIPT_RE = re.compile(r"(<script async type=\"module\">)(.*?)(</script>)", re.S)


def _inject_preindex_bypass(html):
    """Let the webview host page accept a SAME-ORIGIN parent.

    Upstream validates that the page is served from a hostname derived by
    hashing the embedder's origin — the cross-origin (vscode-cdn.net) scheme.
    Served same-origin, that can never hold, so webviews die with "Expected
    <hash> as hostname or subdomain". The added clause accepts the case where
    the declared parent origin IS this page's own origin. It grants nothing an
    attacker can use: ``parentOrigin`` is only ever used as the targetOrigin of
    the ready postMessage, so a foreign page embedding this frame and CLAIMING
    our origin gets a message the browser refuses to deliver to it.

    The same pass turns the module service-worker registration into a classic
    one (see _PRE_REGISTER_OLD): a module worker's script fetch omits
    credentials, so behind the dashboard's cookie auth it receives the SPA
    shell instead of the script.

    The page's own CSP meta pins the inline module script by sha256, so the
    edit re-pins it: the old hash (computed from the original script text) is
    replaced with the hash of the edited text. No CSP change beyond that.
    """
    match = _PRE_SCRIPT_RE.search(html)
    if not match or _PRE_GUARD_OLD not in match.group(2):
        return html
    original = match.group(2)
    edited = original.replace(_PRE_GUARD_OLD, _PRE_GUARD_NEW, 1)
    edited = edited.replace(_PRE_REGISTER_OLD, _PRE_REGISTER_NEW, 1)

    def _csp_hash(text):
        return "'sha256-%s'" % base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")

    html = html[:match.start(2)] + edited + html[match.end(2):]
    return html.replace(_csp_hash(original), _csp_hash(edited), 1)


# ---------------------------------------------------------- proxy request log

#: Last proxied requests (newest last): what the workbench actually asked for
#: through the same-origin route — the wait-and-click diagnostic for anything
#: that renders blank in a real browser. Read via GET debug/proxylog.
_proxy_log = collections.deque(maxlen=300)

#: WebSocket bridge counters since this module loaded (status.proxy.websockets):
#: `opened` upgrades that reached the engine, `failed` ones the engine refused
#: or never answered, `live` bridges open right now.
_ws_stats = {"opened": 0, "failed": 0, "live": 0}


def _log_proxied(method, path, status, note=""):
    _proxy_log.append({"ts": round(time.time(), 3), "method": method, "path": path[:200],
                       "status": status, "note": note})


#: Stuck-engine detection. An engine whose extension host died (OOM → SIGABRT,
#: 2026-10-20) kept answering HTTP — `status.running` stayed true, the workbench
#: HTML and assets were served — but serviced no new WebSocket: its log gained no
#: "New connection established" for any later load, and the page stayed blank
#: through every client reload. The signal is therefore: a workbench document
#: was served (the proxy sees the HTML) and, STUCK_AFTER_S later, the engine's
#: own log still records no connection newer than that serve. Read from the
#: engine log on each status poll (tail only), never from the socket: a healthy
#: engine and a stuck one look identical at handshake time.
STUCK_AFTER_S = 25.0
_ENGINE_CONN_RE = re.compile(rb"^\[(\d\d):(\d\d):(\d\d)\] \[[^\]]*\]\[[^\]]*\]\[ManagementConnection\] New connection established\.", re.M)
_ENGINE_TAIL_BYTES = 256 * 1024
#: Wall-clock stamps of workbench HTML serves since the engine started (newest last).
_html_serves = collections.deque(maxlen=50)
#: One record per WebSocket bridge the proxy carried (newest last): when it opened,
#: frames each way, and how it ended. THIS is what the stuck verdict reads. The
#: first cut read the engine log for "New connection established" and raised
#: false alarms: a workbench that reconnects after a relaunch is logged as
#: "Unknown reconnection token" (alive, answering, not matched), a background tab
#: or a wake-reload can fetch the HTML and never connect, and the log is only
#: written when something happens. The bridge sees the truth directly: a live
#: engine answers a client's first frames within a second; the 2026-10-20 engine
#: accepted the handshake and then sent nothing, ever.
_bridges = collections.deque(maxlen=64)
#: Last moment the engine proved alive on any bridge (a frame to a client, or
#: closing a socket itself); None since this module loaded / the last relaunch.
_engine_alive_at = {"t": None}


def _last_engine_connection(log_path, now=None):
    """Epoch seconds of the newest 'New connection established' in the engine log's tail, or None.

    The engine stamps lines with a local wall-clock HH:MM:SS only; the date is
    taken from the file's mtime (the line is within the tail of what was last
    written), with a midnight wrap when the stamp is later than the mtime's time.
    """
    try:
        size = os.path.getsize(log_path)
        with open(log_path, "rb") as fh:
            fh.seek(max(0, size - _ENGINE_TAIL_BYTES))
            tail = fh.read()
        mtime = os.path.getmtime(log_path)
    except OSError:
        return None
    # The log is appended across engine restarts (`_start` writes a "--- start"
    # marker): only the current engine's section counts, or a connection the
    # previous engine accepted would pass for one of this engine's.
    marker = tail.rfind(b"\n--- start ")
    if marker >= 0:
        tail = tail[marker:]
    matches = _ENGINE_CONN_RE.findall(tail)
    if not matches:
        return None
    h, m, s = (int(x) for x in matches[-1])
    day = time.localtime(mtime)
    stamp = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, h, m, s, 0, 0, -1))
    if stamp > mtime + 5:  # the line was written before midnight, the mtime after
        stamp -= 86400
    return stamp


def _engine_health(state, now=None):
    """{'stuck', 'reason', 'silentBridges', 'aliveAt', 'lastConnection', 'lastServe'}.

    Stuck when some bridge opened since the engine started is STUCK_AFTER_S old,
    still open, has carried frames FROM the client and none back, and the engine
    has shown no life on any bridge (a frame down, or closing a socket itself)
    for STUCK_AFTER_S. A bridge the engine closed is a live engine's answer; a
    bridge whose client never spoke proves nothing. Bridges from before the
    engine started are ignored (a relaunch clears the condition by itself).
    `lastConnection` (engine log) and `lastServe` ride along as diagnostics only.
    """
    now = time.time() if now is None else now
    started = float(state.get("startedAt") or 0) if state else 0
    serves = [t for t in _html_serves if t >= started]
    last_serve = serves[-1] if serves else None
    alive_at = _engine_alive_at["t"]
    if alive_at is not None and alive_at < started:
        alive_at = None
    silent = [b for b in _bridges
              if b["opened"] >= started and not b["closed"] and now - b["opened"] >= STUCK_AFTER_S
              and b["up"] > 0 and b["down"] == 0]
    stuck = bool(silent) and (alive_at is None or now - alive_at >= STUCK_AFTER_S)
    reason = None
    if stuck:
        oldest = min(b["opened"] for b in silent)
        reason = ("the workbench connected %ds ago and the engine has not answered it since; "
                  "its extension host may have died (see engine.log). Relaunch the engine." % int(now - oldest))
    last_conn = _last_engine_connection(os.path.join(str(_ctx.data_dir), ENGINE_LOG)) if _ctx else None
    return {"stuck": stuck, "reason": reason, "silentBridges": len(silent), "aliveAt": alive_at,
            "lastConnection": last_conn, "lastServe": last_serve}


def _debug_proxylog(_request):
    return {"entries": list(_proxy_log), "count": len(_proxy_log),
            "hint": "newest last; note=ws marks websocket upgrades, letterpress the served watermark"}


#: How long the engine gets to accept a WebSocket upgrade before the browser is
#: told the proxy could not reach it (a loopback connect is milliseconds).
WS_UPSTREAM_TIMEOUT_S = 10.0

# ------------------------------------------------------------ Kiro modes (KAS)

#: The Kas_Link path under the proxy's raw route (hook/kas.py handles the frames).
KAS_WS_PATH = PROXY_BASE + "/_kirocrew/kas/ws"
_kas = {"manager": None}


def _kas_log(message):
    if _ctx is not None:
        _ctx.log.info("%s", message)


def _kas_config(key, default=None):
    value = _ctx.config.get(key) if _ctx is not None else None
    return default if value is None else value


def _kas_manager():
    """The one KasManager of this hook module (built on first use; data dir known from early() on)."""
    manager = _kas["manager"]
    if manager is None:
        data_dir = str(_ctx.data_dir) if _ctx is not None else _data_dir_hint["path"]
        manager = kas.KasManager(data_dir, workspaces=lambda: _workspaces(_live_state()), config_get=_kas_config, log=_kas_log)
        _kas["manager"] = manager
    return manager


async def _kas_status(_request):
    """GET kas/status: kiro-cli path/version, login, availability, modes, per-workspace child facts."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _kas_manager().status)   # runs `kiro-cli --version` / `whoami` (cached) off the loop


def _kas_sessions(_request):
    """GET kas/sessions: the hook's index merged with KAS's own ~/.kiro/sessions/<wsHash>/ listing."""
    return kas.sessions_route(_kas_manager())


def _kas_transcript(request):
    """GET kas/sessions/{id}/transcript: the persisted relayed frames of one session."""
    return kas.transcript_route(_kas_manager(), (request.params or {}).get("id"))


def _kas_tasks(request):
    """GET kas/tasks?folder&feature: KAS's task metadata and the feature's spec session for one spec."""
    query = request.query or {}
    folder = (query.get("folder") or [""])[0]
    feature = (query.get("feature") or [""])[0]
    return kas.tasks_route(_kas_manager(), folder, feature)

#: Request headers that belong to THIS hop's upgrade handshake; aiohttp's client
#: writes its own for the upstream one.
_WS_HANDSHAKE_HEADERS = frozenset(("sec-websocket-key", "sec-websocket-version",
                                   "sec-websocket-extensions", "upgrade", "connection"))


async def _proxy_websocket(request, target, headers):
    """Bridge one browser WebSocket to the engine, failing LOUDLY.

    Order matters: the engine side is connected FIRST, and only then is the
    browser's upgrade accepted. The previous shape accepted the browser first
    and swallowed every error, so an upstream connect that failed or hung
    became a socket that opened and silently closed — the workbench then sat
    on a blank page with no error and no reconnect, and the proxy log recorded
    the upgrade as a 101 success. Now an unreachable engine answers 502 before
    any upgrade (the workbench's own connection-failure path shows its error
    and retries), and the log carries what actually happened:
    `ws` on success with the session's duration on close, `ws-upstream-failed`
    with the error otherwise.
    """
    import aiohttp
    from aiohttp import web

    ws_target = "ws://" + target.split("://", 1)[1]
    upstream_headers = {k: v for k, v in headers.items() if k.lower() not in _WS_HANDSHAKE_HEADERS}
    session = aiohttp.ClientSession()
    try:
        upstream = await asyncio.wait_for(
            session.ws_connect(ws_target, headers=upstream_headers, max_msg_size=0, autoping=True),
            timeout=WS_UPSTREAM_TIMEOUT_S,
        )
    except Exception as error:  # noqa: BLE001 — reported, not swallowed
        await session.close()
        _ws_stats["failed"] += 1
        _log_proxied(request.method, request.path, 502, note="ws-upstream-failed: %s" % (error or type(error).__name__))
        _ctx.log.warning("websocket upstream %s failed: %r", ws_target.split("?")[0], error)
        return web.Response(status=502, content_type="text/plain",
                            text="KiroCrew IDE proxy: the engine did not accept the connection (%s)" % (error or type(error).__name__))

    client_ws = web.WebSocketResponse(protocols=("vscode",), max_msg_size=0)
    started = time.time()
    _ws_stats["opened"] += 1
    _ws_stats["live"] += 1
    bridge = {"opened": started, "up": 0, "down": 0, "closed": None, "closedBy": None}
    _bridges.append(bridge)
    _log_proxied(request.method, request.path, 101, note="ws")
    try:
        await client_ws.prepare(request)

        async def pump(source, sink, direction):
            async for message in source:
                if message.type == aiohttp.WSMsgType.TEXT:
                    await sink.send_str(message.data)
                elif message.type == aiohttp.WSMsgType.BINARY:
                    await sink.send_bytes(message.data)
                else:
                    break
                bridge[direction] += 1
                if direction == "down":
                    _engine_alive_at["t"] = time.time()
            # The source ended: whoever stopped talking closed this bridge.
            if bridge["closedBy"] is None:
                bridge["closedBy"] = "engine" if direction == "down" else "client"
                if direction == "down":
                    _engine_alive_at["t"] = time.time()

        pumps = [asyncio.create_task(pump(upstream, client_ws, "down")), asyncio.create_task(pump(client_ws, upstream, "up"))]
        _, pending = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        # The surviving pump is cancelled and awaited: left alone it would later
        # raise into nobody's hands ("Task exception was never retrieved" with
        # ClientConnectionResetError, the recurring crash.log entry).
        for task in pending:
            task.cancel()
        for task in pumps:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 — a dropped socket is normal
                pass
    except Exception:  # noqa: BLE001 — a dropped socket is normal
        pass
    finally:
        try:
            await upstream.close()
        except Exception:  # noqa: BLE001
            pass
        await session.close()
        if not client_ws.closed:
            try:
                await client_ws.close()
            except Exception:  # noqa: BLE001
                pass
        _ws_stats["live"] = max(0, _ws_stats["live"] - 1)
        bridge["closed"] = time.time()
        _log_proxied(request.method, request.path, 101, note="ws-closed after %.1fs by %s (%d up, %d down)"
                     % (bridge["closed"] - started, bridge["closedBy"] or "proxy", bridge["up"], bridge["down"]))
    return client_ws


async def _proxy(request):
    """Reverse-proxy the workbench, WebSockets included, on the dashboard origin."""
    import aiohttp
    from aiohttp import web

    # The hook's own WebSocket for Kiro-mode tabs (hook/kas.py) rides on this raw
    # route: it is the one mod seam that carries an upgrade, and the trampoline
    # means a mod update reaches it without a gateway restart. The engine never
    # emits a `_kirocrew/` path (checked against openvscode-server 1.109.5), and
    # the host's session middleware answers an unauthenticated upgrade itself.
    if request.path.startswith(KAS_WS_PATH):
        if request.headers.get("Upgrade", "").lower() != "websocket":
            return web.Response(status=426, content_type="text/plain", text="KiroCrew IDE: WebSocket upgrade required")
        return await kas.handle_ws(request, _kas_manager(), log=_kas_log)

    origin = _engine_origin()
    if not origin:
        return web.Response(
            status=503, content_type="text/plain",
            text="KiroCrew IDE: no engine running — start it from the KiroCrew IDE app.",
        )
    # The empty-editor watermark ("letterpress"): the workbench fetches one of
    # four SVGs from out/media/; answer those with the greyscale FloofyCrew fox
    # instead. Served here, not patched into the engine, so an engine update
    # changes nothing and nothing of the engine's is modified.
    letterpress = _LETTERPRESS_RE.search(request.path)
    if letterpress:
        # no-cache: the engine served these with an immutable cache before this
        # feature existed, and a cached copy must not pin the old artwork again.
        _log_proxied(request.method, request.path, 200, note="letterpress")
        return web.Response(body=_fox_letterpress(letterpress.group(1)), content_type="image/svg+xml",
                            headers={"Cache-Control": "no-cache"})
    target = origin + request.raw_path  # raw: keeps the base path and query verbatim
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP_HEADERS}

    # The workbench ROOT document: fetch whole, point its webviews at OUR
    # origin, serve rewritten. The engine's product.json aims webviews at
    # https://{{uuid}}.vscode-cdn.net — a third-party origin that browsers with
    # strict storage partitioning (and the KiroCrew desktop app) refuse to run
    # a service worker in, which renders every webview blank. The workbench
    # honours options.webviewEndpoint over that template, and the engine serves
    # the same pre/ files itself, so same-origin is strictly more robust.
    if request.method == "GET" and request.path.rstrip("/") == PROXY_BASE:
        session = aiohttp.ClientSession()
        try:
            upstream = await session.get(target, headers=headers, allow_redirects=False)
            status = upstream.status
            ctype = upstream.headers.get("Content-Type", "text/html")
            body = await upstream.text()
        except Exception as error:  # noqa: BLE001
            await session.close()
            return web.Response(status=502, content_type="text/plain",
                                text="KiroCrew IDE proxy: %s" % error)
        await session.close()
        if status == 200 and "html" in ctype:
            scheme = request.headers.get("X-Forwarded-Proto") or request.scheme
            body = _inject_webview_endpoint(body, scheme, request.headers.get("Host") or request.host)
            body = _inject_gallery(body)  # the browser's gallery client reads the page, not product.json
            body = _inject_profile_seed(body)  # before the order seed: it reads the merged list
            body = _inject_association_seed(body)  # after the list seed (validates ids against it), before the two that read the association
            body = _inject_userdata_seed(body)  # before the new-window seed: that one reads the Default profile's settings this one may write
            body = _inject_new_window_profile(body)  # after the list seed (it needs the names), before the order seed (it reads the payload)
            body = _inject_activity_order(body)
            body = _inject_chrome_style(body)  # the command centre at half width (command_center_scale)
            body = _inject_quick_input_seed(body)  # the command palette opens centred, not over the title bar (quick_input_position)
            body = _inject_terminal_paste(body)  # the desktop app denies clipboard reads: the terminal pastes natively there (terminal_native_paste)
            body = _inject_pane_min_query(body)  # the bundle URL carries the pane minimum (pane_min_body_px)
            # The App passes the dashboard's scheme on the frame URL (fresh at
            # every load); the file it also posts to is the fallback.
            body = _inject_theme_default(body, request.query.get("kideScheme") or _read_scheme())
        _log_proxied(request.method, request.path, status, note="workbench-html")
        if status == 200:
            _html_serves.append(time.time())  # the stuck-engine check's "a document loaded" mark
        return web.Response(status=status, text=body, content_type=ctype.split(";")[0].strip() or "text/html",
                            headers={"Cache-Control": "no-cache"})

    # The webview host page (see _inject_preindex_bypass): fetched whole so the
    # same-origin parent check can be added; everything else it needs
    # (service-worker.js, fake.html, main.js) streams through untouched.
    if request.method == "GET" and request.path.endswith(_PRE_INDEX_SUFFIX):
        session = aiohttp.ClientSession()
        try:
            upstream = await session.get(target, headers=headers, allow_redirects=False)
            status = upstream.status
            body = await upstream.text()
        except Exception as error:  # noqa: BLE001
            await session.close()
            return web.Response(status=502, content_type="text/plain",
                                text="KiroCrew IDE proxy: %s" % error)
        await session.close()
        if status == 200:
            body = _inject_preindex_bypass(body)
        _log_proxied(request.method, request.path, status, note="webview-pre")
        return web.Response(status=status, text=body, content_type="text/html",
                            headers={"Cache-Control": "no-cache"})

    # WebSocket (the workbench's extension-host channel)
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return await _proxy_websocket(request, target, headers)

    # The workbench bundle: served whole with the Pane minimum (PANE_MIN_BODY_KEY)
    # and the sash hover line (SASH_HOVER_PX) rewritten. Always, not only when the
    # pane minimum differs from stock: the hover width is rewritten either way.
    if request.method == "GET" and request.path.endswith(_WORKBENCH_JS_SUFFIX):
        return await _serve_workbench_bundle(request, target, headers, _pane_min_body())

    # Plain HTTP, streamed both ways
    session = aiohttp.ClientSession(auto_decompress=False)
    try:
        upstream = await session.request(
            request.method, target, headers=headers,
            data=request.content, allow_redirects=False,
        )
    except Exception as error:  # noqa: BLE001
        await session.close()
        return web.Response(status=502, content_type="text/plain",
                            text="KiroCrew IDE proxy: %s" % error)
    _log_proxied(request.method, request.path, upstream.status)
    response = web.StreamResponse(status=upstream.status, reason=upstream.reason)
    for key, value in upstream.headers.items():
        if key.lower() not in _HOP_HEADERS:
            response.headers[key] = value
    await response.prepare(request)
    try:
        async for chunk in upstream.content.iter_chunked(64 * 1024):
            await response.write(chunk)
        await response.write_eof()
    finally:
        upstream.release()
        await session.close()
    return response


async def _proxy_trampoline(request):
    """Dispatch to the NEWEST hook module's `_proxy`.

    The aiohttp route is registered once, at gateway start, and captures its
    handler for the process's lifetime — but a `floofy install --now` re-imports
    this module with new code. Resolving `_proxy` through `sys.modules` at call
    time means a mod update takes effect on the next request instead of waiting
    for the next gateway restart (the 0.8.0 letterpress/order features would
    otherwise sit dormant). Falls back to this module's own `_proxy`.
    """
    handler = _proxy
    for name, module in list(sys.modules.items()):
        if name.startswith("floofy_mods.") and name.endswith(".hook") and "kirocrew" in name:
            candidate = getattr(module, "_proxy", None)
            if callable(candidate):
                handler = candidate
    return await handler(request)


def _add_proxy_route(result, *args, **kwargs):
    """`after` hook on the host's app-route registration: add our raw route.

    The host passes the aiohttp application; the router is still open at that
    point, so this is the one place a mod can add a WebSocket-capable route.
    """
    app = args[0] if args else kwargs.get("app")
    try:
        app.router.add_route("*", PROXY_BASE, _proxy_trampoline)
        app.router.add_route("*", PROXY_BASE + "/{path:.*}", _proxy_trampoline)
        _proxy_state["registered"] = True
        host_routes = sys.modules.get(ROUTES_MODULE)
        if host_routes is not None:      # survives a reload of this module
            setattr(host_routes, PROXY_RECORD_ATTR,
                    {"registered": True, "base": PROXY_BASE, "pid": os.getpid()})
    except Exception as error:  # noqa: BLE001 — never break host startup
        _proxy_state["error"] = str(error)
    return result


#: The host module whose route registration we wrap.
ROUTES_MODULE = "kiro_crew.apps.routes"


def _rebind_consumers(original, wrapper):
    """Point every imported module that holds `original` by name at `wrapper`; returns the module names.

    The dashboard's own routes module does `from kiro_crew.apps.routes import
    register_app_routes` at import time and calls THAT name when it builds the
    app (`dashboard/routes/system.py`). KiroCrew ≤ 0.13 imported
    `kiro_crew.platform.bootstrap` (where the early shim runs) before any of
    the dashboard route modules, so the lazy armer wrapped the function the
    instant its module executed and every later `from … import` picked up the
    wrapper. 0.14 imports bootstrap only from `slack/gateway.py`, after the
    dashboard route modules have executed and bound the original: the shim
    then found the module present, wrapped the attribute, and the host still
    called the copy it already held, so the same-origin route was never added
    (2026-12-02, KiroCrew 0.14.0.6). Rebinding the stale copies closes that
    gap whatever the host's import order. Read-only on anything that is not an
    exact reference to `original`; never raises.
    """
    touched = []
    for name, module in list(sys.modules.items()):
        if name == ROUTES_MODULE or not isinstance(module, types.ModuleType):
            continue
        try:
            if module.__dict__.get("register_app_routes") is original:
                module.register_app_routes = wrapper
                touched.append(name)
        except Exception:  # noqa: BLE001 — a hostile module must not break the arm
            continue
    return touched


def _wrap_register(module):
    """Replace `register_app_routes` on an already-executed host module; returns the consumers rebound."""
    original = getattr(module, "register_app_routes", None)
    if original is None or getattr(original, "__floofy_ide__", False):
        return []

    def wrapper(app, *args, **kwargs):
        result = original(app, *args, **kwargs)
        _add_proxy_route(result, app)
        return result

    wrapper.__floofy_ide__ = True
    wrapper.__wrapped__ = original      # the original stays recoverable
    module.register_app_routes = wrapper
    return _rebind_consumers(original, wrapper)


class _LazyArmer:
    """A meta-path finder that wraps `ROUTES_MODULE` as the HOST imports it.

    Importing a host module from `early()` is unsafe: at that moment the host's
    package graph is only half-initialised, so pulling
    `kiro_crew.apps.routes` (→ bridges → cron_sdk → … → platform) raises a
    circular ImportError AND leaves partially initialised modules in
    `sys.modules`, which then breaks the host's own later imports — it takes
    down the `kirocrew` CLI, not just this mod. So nothing is imported here.
    This finder only reacts when the host itself imports that module, at which
    point its parent package is already in `sys.modules` and `path` is the
    parent's `__path__` — so `PathFinder` resolves it without importing
    anything. It wraps the loader's `exec_module` to patch the module the
    instant it finishes executing, then removes itself. One shot, fail-open.
    """

    def __init__(self, log):
        self._log = log
        self._busy = False

    def find_spec(self, fullname, path=None, target=None):
        if fullname != ROUTES_MODULE or self._busy:
            return None
        try:
            from importlib.machinery import PathFinder

            self._busy = True
            try:
                spec = PathFinder.find_spec(fullname, path)
            finally:
                self._busy = False
            if spec is None or spec.loader is None:
                return None
            loader = spec.loader
            original_exec = loader.exec_module

            def exec_module(module, _original=original_exec):
                _original(module)
                try:
                    _wrap_register(module)
                    _proxy_state["armed"] = True
                    self._log("same-origin proxy armed at %s" % PROXY_BASE)
                except Exception as error:  # noqa: BLE001
                    _proxy_state["error"] = "wrap failed: %s" % error
                finally:
                    self._remove()

            loader.exec_module = exec_module
            return spec
        except Exception as error:  # noqa: BLE001 — never break a host import
            _proxy_state["error"] = "armer failed: %s" % error
            self._remove()
            return None

    def _remove(self):
        try:
            sys.meta_path.remove(self)
        except ValueError:
            pass


def early(ctx):
    """Runs before the host composes the gateway (part `"early": true`).

    The early shim's context is deliberately minimal — `mod_id`, `mod_dir`,
    `host_home`, `data_home`, `bootstrap`, `state` and a `log(message)`
    CALLABLE (no `ctx.hooks`, no `ctx.data_dir`; those belong to `activate`).
    This function imports NO host module: see `_LazyArmer`.
    """
    _data_dir_hint["path"] = os.path.join(
        str(ctx.data_home), "mods", ctx.mod_id, ".floofy"
    )
    try:
        already = sys.modules.get(ROUTES_MODULE)
        if already is not None:          # host got there first: patch in place
            rebound = _wrap_register(already)
            _proxy_state["armed"] = True
            ctx.log("same-origin proxy armed at %s (module present; %d import-bound consumer(s) rebound%s)"
                    % (PROXY_BASE, len(rebound), ": " + ", ".join(rebound) if rebound else ""))
            return
        sys.meta_path.insert(0, _LazyArmer(ctx.log))
        ctx.log("same-origin proxy will arm when the host builds its routes")
    except Exception as error:  # noqa: BLE001 — must never break host startup
        _proxy_state["error"] = "early failed: %s" % error
        ctx.log("same-origin proxy NOT armed: %s" % error)


# --------------------------------------------------------------- lifecycle

def activate(ctx):
    global _ctx
    _ctx = ctx
    ctx.routes.add("GET", "status", _status)
    ctx.routes.add("POST", "start", _start)
    ctx.routes.add("POST", "stop", _stop)
    ctx.routes.add("POST", "relaunch", _relaunch)
    ctx.routes.add("POST", "workspaces/open", _workspaces_open)
    ctx.routes.add("POST", "workspaces/close", _workspaces_close)
    ctx.routes.add("POST", "settings/idle-unload", _set_idle_unload)
    ctx.routes.add("GET", "profiles/associations", _associations_get)
    ctx.routes.add("POST", "profiles/associations", _associations_set)
    ctx.routes.add("GET", USERDATA_ROUTE, _userdata_get)
    ctx.routes.add("POST", USERDATA_ROUTE, _userdata_set)
    ctx.routes.add("GET", "engines", _engines)
    ctx.routes.add("POST", "engines/install", _engines_install)
    ctx.routes.add("POST", "extensions/install", _extensions_install)
    ctx.routes.add("GET", "extensions/install", _extensions_install_status)
    ctx.routes.add("POST", "skills/import", _skills_import)
    ctx.routes.add("GET", "browse", _browse)
    ctx.routes.add("GET", "gitdiff", _gitdiff)
    ctx.routes.add("GET", "theme", _theme_get)
    ctx.routes.add("POST", "theme", _theme_set)
    ctx.routes.add("POST", "bridge/probe", _bridge_probe)
    ctx.routes.add("GET", "debug/proxylog", _debug_proxylog)
    ctx.routes.add("GET", "kas/status", _kas_status)
    ctx.routes.add("GET", "kas/sessions", _kas_sessions)
    ctx.routes.add("GET", "kas/sessions/{id}/transcript", _kas_transcript)
    ctx.routes.add("GET", "kas/tasks", _kas_tasks)
    # Workspace checkpoints behind the chat's "Revert changes" (hook/checkpoints.py):
    # git-based, the folder must be one of the engine's open workspaces.
    checkpoints.routes(ctx, str(ctx.data_dir), lambda: _workspaces(_live_state()))
    if _proxy_armed_but_unreached() and not _proxy_state["error"]:
        # The host built its routes through a reference bound before the wrap: this
        # process never gets the route. Say so in the status (the App page shows it)
        # rather than serve the engine on its own port as if nothing were wrong.
        _proxy_state["error"] = PROXY_UNREACHED_ERROR
        ctx.log.warning("same-origin proxy: %s", PROXY_UNREACHED_ERROR)
    state = _live_state()
    if state and _mode_mismatch(state):
        # Typically: the engine predates the gateway restart that armed the
        # proxy. Relaunch it in the same folder so the page never has to ask
        # for a second port forward. The workbench itself reconnects.
        folder = state.get("folder")
        ctx.log.info("adopted engine pid=%s serves in %s mode but the proxy is %s; relaunching in %s",
                     state.get("pid"), "proxied" if state.get("proxied") else "direct",
                     "live" if _proxy_registered() else "unavailable", folder)
        _stop(None)
        result = _start(_FolderRequest(folder))
        state = result[1].get("server") if isinstance(result, tuple) else result.get("server")
        if not state:
            ctx.log.warning("relaunch failed: %s", result)
    if state:
        ctx.state["server"] = {"port": state["port"], "folder": state["folder"],
                               "engine": state.get("engine")}
        ctx.log.info("adopted running engine: pid=%s port=%s proxied=%s",
                     state["pid"], state["port"], state.get("proxied"))
        # The registry entry is rewritten with the current hook's metadata so a
        # fix to it (0.14.2: application scope, without which the bridge is
        # missing from every non-default profile) applies to the adopted engine
        # too; the extension folder itself is left alone.
        if _reregister_extension():
            ctx.log.info("bridge extension re-registered for the adopted engine")
    # The gallery's port is per gateway process; a running engine read the old
    # one from product.json at ITS start. Re-point the file now (the Extensions
    # view reads serviceUrl from the server's product on each window load), and
    # let the status say whether a relaunch is still needed.
    _apply_gallery()
    ctx.log.info("KiroCrew IDE hook active (engine=%s)", _engine()[0])


class _FolderRequest:
    """The minimal request `_start` reads when the hook relaunches an engine itself."""

    def __init__(self, folder):
        self._folder = folder

    def json(self):
        return {"folder": self._folder} if self._folder else {}


def deactivate(ctx):
    # Deliberately leaves a running engine alone: a Loader reload or host
    # update must not close the user's editor. `POST stop` is the off switch.
    # The gallery listener IS closed: it belongs to this module instance, and
    # the reloaded one rebinds the same port (product.json stays valid).
    global _ctx
    with _gallery_lock:
        service = _gallery["service"]
        _gallery["service"] = None
    if service:
        try:
            service.stop()
        except Exception:  # noqa: BLE001
            pass
    # The kiro-cli children ARE closed: a reloaded hook would not know them, and a
    # child it does not know holds its sessions against the one it spawns next.
    manager = _kas["manager"]
    _kas["manager"] = None
    if manager is not None:
        try:
            manager.kill_all_sync()
        except Exception:  # noqa: BLE001
            pass
    _ctx = None
