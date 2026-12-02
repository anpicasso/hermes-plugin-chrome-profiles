"""v3 regression tests: public-API-only, provider contract, and plugin mechanics.

Run against the installed Hermes source::

    PYTHONPATH=~/.hermes/hermes-agent HERMES_HOME="$(mktemp -d)" \\
        python -m unittest discover -s tests -v

``test_no_private_hermes_imports`` is the regression for issue #6: the plugin
must import no Hermes module outside the public list, so a host refactor can
never break it the way ``tools.browser_session_cdp`` did.
"""

from __future__ import annotations

import os
import importlib.util
import json
import re
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))  # siblings import each other as plain modules (provider, browsers)

import browsers  # noqa: E402
import provider  # noqa: E402

# Allowed Hermes imports in plugin source: the public whole-modules the v3 code uses.
_ALLOWED_HERMES_ROOTS = ("hermes_constants", "agent.browser_provider")
_FORBIDDEN_HERMES_ROOTS = ("tools", "hermes_cli", "agent", "browser", "gateway", "plugins", "cli",
                           "hermes_state", "pm", "providers", "utils", "hermes_platform")


def _load_plugin():
    spec = importlib.util.spec_from_file_location("chrome_profiles_plugin", _ROOT / "__init__.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plugin = _load_plugin()


class _StubCtx:
    """Minimal ctx double: settings dict + captured calls; never touches the host."""

    def __init__(self):
        self.settings = {}
        self.registered = {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def set_config(self, key, value):
        self.settings[key] = value

    def register_browser_provider(self, provider):
        self.registered["browser_provider"] = provider

    def register_tool(self, **kwargs):
        self.registered["tool"] = kwargs

    def register_command(self, *args, **kwargs):
        self.registered["command"] = (args, kwargs)

    def on_unload(self, callback):
        self.registered["on_unload"] = callback


class _FakeCdpHandler(BaseHTTPRequestHandler):
    """Loopback CDP discovery endpoint: /json/version + /json, nothing else."""

    def do_GET(self):
        body = json.dumps({"Browser": "FakeChrome/1.0",
                           "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.server.server_port}"
                                                   "/devtools/browser/fake"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):  # keep unittest output clean
        pass


def _fake_cdp_server():
    server = HTTPServer(("127.0.0.1", 0), _FakeCdpHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class NoPrivateImports(unittest.TestCase):
    """The issue #6 regression: no Hermes-internal imports anywhere in the plugin."""

    def test_no_private_hermes_imports(self):
        pattern = re.compile(r"^\s*(?:from|import)\s+([A-Za-z_][\w.]*)", re.M)
        offenders = []
        for path in sorted(_ROOT.glob("*.py")):
            for module in pattern.findall(path.read_text(encoding="utf-8")):
                root = module.split(".")[0]
                if root not in _FORBIDDEN_HERMES_ROOTS:
                    continue
                if any(module == allowed or module.startswith(allowed + ".")
                       for allowed in _ALLOWED_HERMES_ROOTS):
                    continue
                offenders.append(f"{path.name}: {module}")
        self.assertEqual(offenders, [], "private Hermes imports found")

    def test_no_import_of_moved_modules_or_private_helpers(self):
        pattern = re.compile(
            r"^(?:from|import)\s+(\S+)", re.M)
        forbidden = ("browser_session_cdp", "browser_session_lifecycle", "browser_connect",
                     "set_live_cdp_override", "live_cdp_override", "cleanup_profile_browsers",
                     "ensure_cdp_supervisor", "stop_cdp_supervisor")
        for name in ("__init__.py", "provider.py", "browsers.py"):
            for module in pattern.findall((_ROOT / name).read_text(encoding="utf-8")):
                self.assertFalse(any(f in module for f in forbidden),
                                 f"{name} imports a moved/private seam: {module}")


class ProviderContract(unittest.TestCase):
    """The agent.browser_provider.BrowserProvider contract, against a fake CDP endpoint."""

    def setUp(self):
        self.ctx = _StubCtx()
        self.server = _fake_cdp_server()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port
        self.ctx.settings = {"active_profile": "box",
                             "profiles": {"box": {"port": self.port}}}
        self.provider = provider.ChromeProfilesProvider(self.ctx)

    def test_name_and_availability(self):
        self.assertEqual(self.provider.name, "chrome-profiles")
        self.assertEqual(self.provider.display_name, "Chrome Profiles")
        self.assertTrue(self.provider.is_available())

    def test_create_session_returns_the_contract(self):
        session = self.provider.create_session("task-1")
        self.assertEqual(session["session_name"], "chrome-profiles-box")
        self.assertTrue(session["bb_session_id"])
        self.assertEqual(session["cdp_url"], f"http://127.0.0.1:{self.port}")
        self.assertIsInstance(session["features"], dict)

    def test_create_session_rereads_the_active_profile_every_call(self):
        self.ctx.settings["profiles"]["box"]["host"] = "127.0.0.1"  # remote form, same server
        self.provider.create_session("task-1")
        self.ctx.settings["active_profile"] = ""
        with self.assertRaises(RuntimeError):
            self.provider.create_session("task-2")
        self.ctx.settings["active_profile"] = "box"
        session = self.provider.create_session("task-3")
        self.assertEqual(session["cdp_url"], f"http://127.0.0.1:{self.port}")

    def test_no_active_profile_raises_actionably(self):
        self.ctx.settings["active_profile"] = ""
        with self.assertRaises(RuntimeError) as caught:
            self.provider.create_session("task-1")
        self.assertIn("browser_profile", str(caught.exception))

    def test_unknown_or_broken_profile_raises_actionably(self):
        self.ctx.settings["active_profile"] = "missing"
        with self.assertRaises(RuntimeError) as caught:
            self.provider.create_session("task-1")
        self.assertIn("missing", str(caught.exception))
        self.ctx.settings["active_profile"] = "bad"
        self.ctx.settings["profiles"]["bad"] = {"port": "9222"}
        with self.assertRaises(RuntimeError) as caught:
            self.provider.create_session("task-1")
        self.assertIn("misconfigured", str(caught.exception))

    def test_close_session_and_emergency_cleanup_are_noops(self):
        self.assertTrue(self.provider.close_session("whatever"))
        self.assertIsNone(self.provider.emergency_cleanup("whatever"))

    def test_register_wires_provider_tool_command_and_unload(self):
        ctx = _StubCtx()
        self.assertIsNone(plugin.register(ctx))
        self.assertIn("browser_provider", ctx.registered)
        self.assertEqual(ctx.registered["browser_provider"].name, "chrome-profiles")
        self.assertEqual(ctx.registered["tool"]["name"], "browser_profile")
        self.assertIn("browser-profile", str(ctx.registered["command"]))
        self.assertIn("on_unload", ctx.registered)


class ToolHandler(unittest.TestCase):
    """browser_profile: switch persists via ctx.set_config and reads back."""

    def setUp(self):
        self.server = _fake_cdp_server()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.ctx = _StubCtx()
        self.ctx.settings = {"profiles": {"work": {"port": self.server.server_port}}}
        provider.ChromeProfilesProvider(self.ctx)

    def test_switch_persists_and_reports(self):
        payload = json.loads(plugin.browser_profile({"name": "work"}))
        self.assertTrue(payload["success"])
        self.assertEqual(self.ctx.settings["active_profile"], "work")
        self.assertEqual(payload["cdp_url"], f"http://127.0.0.1:{self.server.server_port}")

    def test_switch_unknown_profile_does_not_persist(self):
        payload = json.loads(plugin.browser_profile({"name": "nope"}))
        self.assertIn("error", payload)
        self.assertEqual(payload["available"], ["work"])
        self.assertNotIn("active_profile", self.ctx.settings)

    def test_disconnect_clears_the_active_profile(self):
        self.ctx.settings["active_profile"] = "work"
        payload = json.loads(plugin.browser_profile({"disconnect": True}))
        self.assertTrue(payload["success"])
        self.assertEqual(self.ctx.settings["active_profile"], "")

    def test_listing_reports_active_and_reachable(self):
        self.ctx.settings["active_profile"] = "work"
        listing = json.loads(plugin.browser_profile({}))
        self.assertEqual(listing["active"], "work")
        self.assertTrue(listing["profiles"][0]["reachable"])

    def test_handler_never_raises(self):
        with mock.patch.object(provider, "profiles", side_effect=RuntimeError("boom")):
            payload = json.loads(plugin.browser_profile({}))
        self.assertIn("error", payload)


class Mechanics(unittest.TestCase):
    """Holder probe binding, port checks, executable lookup — the browsers.py subset."""

    def test_cdp_ready_rejects_a_non_cdp_port(self):
        squatter = socket.socket()
        squatter.bind(("127.0.0.1", 0))
        squatter.listen(1)
        self.addCleanup(squatter.close)
        port = squatter.getsockname()[1]
        # Accept one connection so the listener holds an ESTABLISHED peer, not just
        # a backlog entry a fast probe could race against.
        probe = socket.create_connection(("127.0.0.1", port), timeout=1.0)
        accepted, _ = squatter.accept()
        self.addCleanup(probe.close)
        self.addCleanup(accepted.close)
        self.assertTrue(browsers.port_in_use(port, timeout=0.5))
        self.assertFalse(browsers.cdp_ready(f"http://127.0.0.1:{port}", timeout=0.5))
        self.assertIsNone(browsers.discover_local_cdp(port, timeout=0.5))

    def test_holder_probe_binds_on_browser_identity_not_path_mentions(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(browsers.holder_of(tmp))
            # A python -c comment mentioning the dir: not a browser binary, must not match.
            decoy = subprocess.Popen([sys.executable, "-c",
                                      f"import time; time.sleep(30)  # chrome --user-data-dir={tmp}"])
            try:
                self.assertIsNone(browsers.holder_of(tmp))
            finally:
                decoy.terminate()
                decoy.wait(timeout=5)
            # A browser-identity argv0 whose cmdline carries the exact dir: must match.
            holder = subprocess.Popen(
                [self._browser_named_copy(tmp), "-c", "import time; time.sleep(30)",
                 f"--user-data-dir={tmp}"])
            try:
                holder_pid = browsers.holder_of(tmp)
                self.assertIsNotNone(holder_pid)
                self.assertIn("chrome", holder_pid)
            finally:
                holder.terminate()
                holder.wait(timeout=5)

    @staticmethod
    def _browser_named_copy(tmp: str) -> str:
        import shutil
        target = Path(tmp) / "chrome"
        shutil.copy2(sys.executable, target)  # any executable; identity comes from argv0
        return str(target)

    def test_unknown_family_and_missing_binary_refuse(self):
        self.assertFalse(browsers.known_browser("firefox"))
        self.assertIsNone(browsers.executable("firefox"))

    def test_local_spec_launch_missing_binary_errors(self):
        spec, err = provider.resolve("x", {"port": 9250, "browser": "chrome",
                                           "binary": "/nope/chrome"})
        self.assertIsNone(spec)
        self.assertIn("no executable", err)


class RealBrowserIntegration(unittest.TestCase):
    """Launch the packaged Chromium headless and drive create_session end-to-end.

    Skipped when no Chromium-family binary is installed; on CI-less hosts this is
    the actual proof that a launched profile browser yields a working CDP URL.
    """

    @staticmethod
    def _test_binary():
        import glob
        candidates = [os.environ.get("CHROME_PROFILES_TEST_BINARY"),
                      *glob.glob("/home/xithus/.hermes/tools/chromium-*/chrome-linux*/chrome")]
        found = next((c for c in candidates if c and os.path.isfile(c)), None)
        return found or browsers.executable(browsers.first_installed() or "chrome")

    def test_launched_profile_browser_serves_cdp(self):
        binary = self._test_binary()
        if not binary:
            self.skipTest("no Chromium-family browser installed")
        port = self._free_port()
        spec = {"name": "itest", "remote": False, "browser": "chromium", "binary": binary,
                "port": port, "data_dir": tempfile.mkdtemp(prefix="cp-itest-"),
                "profile_directory": "", "headless": True, "url": None}
        self.addCleanup(__import__("shutil").rmtree, spec["data_dir"], True)
        ctx = _StubCtx()
        ctx.settings = {"active_profile": "itest", "profiles": {"itest": {"port": port}}}
        provider_obj = provider.ChromeProfilesProvider(ctx)
        with mock.patch.object(provider, "resolve", return_value=(spec, None)), \
             mock.patch.object(provider, "profiles", return_value={"itest": {"port": port}}):
            session = provider_obj.create_session("itest-task")
        self.assertIn("cdp_url", session)
        self.assertTrue(browsers.cdp_ready(session["cdp_url"], timeout=2.0))
        provider.terminate_launched()
        self.assertEqual(list(provider._launched), [])

    @staticmethod
    def _free_port():
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        return port


if __name__ == "__main__":
    unittest.main()
