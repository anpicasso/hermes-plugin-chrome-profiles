"""Launch-argv tests: the anti-throttling trio keeps minimized/occluded headed
windows and background tabs at full speed, so it must reach the launched argv
by default and disappear on an explicit ``unthrottled: false``.

Run against the installed Hermes source::

    PYTHONPATH=~/.hermes/hermes-agent python -m unittest discover -s tests -v
"""

import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_PLUGIN_PATH = Path(__file__).resolve().parents[1] / "__init__.py"
_spec = importlib.util.spec_from_file_location("chrome_profiles_plugin", _PLUGIN_PATH)
assert _spec and _spec.loader
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

TRIO = set(plugin._UNTHROTTLED_FLAGS)


class _FakeProc:
    def poll(self):
        return None  # still running: the readiness loop must consult CDP discovery


def _launch_argv(spec):
    """Run ``_launch`` with every side effect mocked out; return the argv it built."""
    captured = {}

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        return _FakeProc()

    with tempfile.TemporaryDirectory() as tmp, \
            mock.patch.object(plugin, "_holder_of", return_value=None), \
            mock.patch.object(plugin.subprocess, "Popen", side_effect=fake_popen), \
            mock.patch("hermes_cli.browser_connect.discover_local_cdp_url",
                       return_value="http://127.0.0.1:12345"):
        spec = dict(spec, data_dir=tmp)
        url, err = plugin._launch(spec)
        assert err is None, err
        assert url == "http://127.0.0.1:12345", url
    return captured["argv"]


class LaunchFlags(unittest.TestCase):
    def _spec(self, **overrides):
        return {"name": "probe", "browser": "chrome", "binary": "chrome",
                "port": 12345, "data_dir": "", "profile_directory": "",
                "headless": False, "unthrottled": True, **overrides}

    def test_unthrottled_trio_reaches_argv_by_default(self):
        argv = _launch_argv(self._spec())
        missing = TRIO - set(argv)
        self.assertFalse(missing, f"anti-throttling flags missing from launch argv: {missing}")

    def test_unthrottled_opt_out_omits_the_trio(self):
        argv = _launch_argv(self._spec(unthrottled=False))
        present = TRIO & set(argv)
        self.assertFalse(present, f"opted-out profile still launched with: {present}")

    def test_disable_features_occurs_exactly_once(self):
        # Chromium only honors one --disable-features occurrence; a second one would
        # silently drop Translate (or any merged feature) from the launch.
        argv = _launch_argv(self._spec())
        occurrences = [a for a in argv if a.startswith("--disable-features=")]
        self.assertEqual(len(occurrences), 1, occurrences)


if __name__ == "__main__":
    unittest.main()
