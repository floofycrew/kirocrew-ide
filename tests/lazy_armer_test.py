"""The lazy armer must patch the target module when it is really imported.

Builds a throwaway package on disk with the same name shape as the host's
(`kiro_crew.apps.routes` is simulated by pointing ROUTES_MODULE at it), imports
it the normal way, and checks the armer wrapped `register_app_routes` and then
removed itself from sys.meta_path.
"""

import importlib
import importlib.util
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(HERE, "..", "hook", "__init__.py")


def load_hook():
    sys.modules.setdefault("floofy", types.ModuleType("floofy"))
    spec = importlib.util.spec_from_file_location("kirocrew_ide_hook_lazy", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    hook = load_hook()
    tmp = tempfile.mkdtemp(prefix="floofy-armer-")

    # A stand-in for the host package: pkg/sub/routes.py
    pkg = os.path.join(tmp, "fakehost", "apps")
    os.makedirs(pkg)
    open(os.path.join(tmp, "fakehost", "__init__.py"), "w").close()
    open(os.path.join(pkg, "__init__.py"), "w").close()
    with open(os.path.join(pkg, "routes.py"), "w") as handle:
        handle.write("registered = []\n"
                     "def register_app_routes(app):\n"
                     "    registered.append(app)\n"
                     "    return 'original'\n")
    sys.path.insert(0, tmp)
    hook.ROUTES_MODULE = "fakehost.apps.routes"

    added = []

    def fake_add(result, app):
        added.append(app)
        hook._proxy_state["registered"] = True
        return result

    hook._add_proxy_route = fake_add

    messages = []
    ctx = types.SimpleNamespace(
        mod_id="kirocrew-ide", mod_dir=tmp, host_home=tmp,
        data_home=os.path.join(tmp, "floofy"), bootstrap=None, state={},
        log=messages.append,
    )
    meta_before = len(sys.meta_path)
    hook.early(ctx)
    assert len(sys.meta_path) == meta_before + 1

    # The real import — this is what the host does.
    routes = importlib.import_module("fakehost.apps.routes")
    assert hook._proxy_state["armed"] is True, "the armer did not fire"
    assert len(sys.meta_path) == meta_before, "the armer did not remove itself"

    result = routes.register_app_routes("THE_APP")
    assert result == "original", result
    assert routes.registered == ["THE_APP"], routes.registered
    assert added == ["THE_APP"], "our route adder did not receive the app: %s" % added
    print("lazy armer OK: fired on real import, original ran, app forwarded")
    print("messages:", messages)

    # KiroCrew 0.14's order: the host imports its routes module AND a consumer
    # binds the function by name (`from kiro_crew.apps.routes import
    # register_app_routes`, dashboard/routes/system.py) BEFORE the shim runs.
    # early() must then wrap the attribute AND repoint the consumer's copy, or
    # the host builds its routes through the original and the proxy route is
    # never added while the marker says it was (the nested-dashboard bug).
    hook2 = load_hook()
    with open(os.path.join(pkg, "routes2.py"), "w") as handle:
        handle.write("registered = []\n"
                     "def register_app_routes(app):\n"
                     "    registered.append(app)\n"
                     "    return 'original'\n")
    consumer_dir = os.path.join(tmp, "fakehost", "dashboard")
    os.makedirs(consumer_dir)
    open(os.path.join(consumer_dir, "__init__.py"), "w").close()
    with open(os.path.join(consumer_dir, "system.py"), "w") as handle:
        handle.write("from fakehost.apps.routes2 import register_app_routes\n"
                     "def register(app):\n"
                     "    return register_app_routes(app)\n")
    with open(os.path.join(consumer_dir, "other.py"), "w") as handle:
        handle.write("register_app_routes = 'not the function'\n")   # same name, different object: left alone
    routes2 = importlib.import_module("fakehost.apps.routes2")
    system = importlib.import_module("fakehost.dashboard.system")
    other = importlib.import_module("fakehost.dashboard.other")
    original = routes2.register_app_routes
    assert system.register_app_routes is original, "the consumer holds the original before the shim"
    hook2.ROUTES_MODULE = "fakehost.apps.routes2"
    added2 = []

    def fake_add2(result, app):
        added2.append(app)
        hook2._proxy_state["registered"] = True
        return result

    hook2._add_proxy_route = fake_add2
    messages2 = []
    ctx2 = types.SimpleNamespace(mod_id="kirocrew-ide", mod_dir=tmp, host_home=tmp,
                                 data_home=os.path.join(tmp, "floofy"), bootstrap=None, state={}, log=messages2.append)
    meta_before = len(sys.meta_path)
    hook2.early(ctx2)
    assert len(sys.meta_path) == meta_before, "module present: no armer installed"
    assert hook2._proxy_state["armed"] is True
    assert getattr(routes2.register_app_routes, "__floofy_ide__", False), "the module attribute is wrapped"
    assert system.register_app_routes is routes2.register_app_routes, "the consumer's import-bound copy is rebound to the wrapper"
    assert other.register_app_routes == "not the function", "a same-named non-reference is untouched"
    assert any("1 import-bound consumer(s) rebound: fakehost.dashboard.system" in m for m in messages2), messages2
    # Before the route is added, "registered" is NOT inferred from the wrapper being in place.
    assert hook2._proxy_registered() is False, "a wrapper that has not run is not a live route"
    assert hook2._proxy_armed_but_unreached() is True
    # The host builds its routes the way 0.14 does: through the consumer's name.
    assert system.register("APP14") == "original"
    assert routes2.registered == ["APP14"]
    assert added2 == ["APP14"], "the route adder ran through the consumer's call: %s" % added2
    assert hook2._proxy_registered() is True
    assert hook2._proxy_armed_but_unreached() is False
    # Idempotent: a second early() on the same process neither re-wraps nor re-rebinds.
    hook2.early(ctx2)
    assert routes2.register_app_routes.__wrapped__ is original, "wrapped exactly once"
    print("module-present arm OK: consumer rebound, route added through the host's own call, registered only once the route exists")


if __name__ == "__main__":
    main()
