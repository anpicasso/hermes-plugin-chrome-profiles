"""Check how the local profile's unthrottled setting reaches Chromium's argv.

Run against the installed Hermes source::

    PYTHONPATH=~/.hermes/hermes-agent python -m unittest discover -s tests -v
"""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_PLUGIN_PATH = Path(__file__).resolve().parents[1] / "__init__.py"
_spec = importlib.util.spec_from_file_location("chrome_profiles_plugin", _PLUGIN_PATH)
assert _spec and _spec.loader
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

TRIO = {
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
}


def _launch_argv(**overrides):
    """Resolve a real profile, but never spawn a browser or contact its port."""
    with tempfile.TemporaryDirectory() as tmp, \
            mock.patch.dict(plugin._launched), \
            mock.patch.object(plugin, "_holder_of", return_value=None), \
            mock.patch.object(plugin.subprocess, "Popen") as popen, \
            mock.patch("hermes_cli.browser_connect.discover_local_cdp_url",
                       return_value="http://127.0.0.1:12345"):
        spec, err = plugin._resolve("probe", {"port": 12345, "browser": "chrome",
                                            "binary": sys.executable, "data_dir": tmp, **overrides})
        assert spec is not None, err
        url, err = plugin._launch(spec)
        assert err is None, err
        assert url == "http://127.0.0.1:12345", url
        return popen.call_args.args[0]


class LaunchFlags(unittest.TestCase):
    def test_unthrottled_trio_reaches_argv_by_default(self):
        argv = _launch_argv()
        missing = TRIO - set(argv)
        self.assertFalse(missing, f"anti-throttling flags missing from launch argv: {missing}")

    def test_unthrottled_opt_out_omits_the_trio(self):
        argv = _launch_argv(unthrottled=False)
        present = TRIO & set(argv)
        self.assertFalse(present, f"opted-out profile still launched with: {present}")

    def test_unthrottled_rejects_non_booleans(self):
        for value in ("false", "true", 0, 1, None):
            with self.subTest(value=value):
                spec, err = plugin._resolve("probe", {"port": 12345, "browser": "chrome",
                                                      "binary": sys.executable, "unthrottled": value})
                self.assertIsNone(spec)
                self.assertIn("unthrottled", err)

    def test_disable_features_occurs_exactly_once(self):
        # Chromium only honors one --disable-features occurrence; a second one would
        # silently drop Translate (or any merged feature) from the launch.
        argv = _launch_argv()
        occurrences = [a for a in argv if a.startswith("--disable-features=")]
        self.assertEqual(len(occurrences), 1, occurrences)


if __name__ == "__main__":
    unittest.main()
