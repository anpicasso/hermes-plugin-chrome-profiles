"""chrome-profiles — point Hermes' browser tasks at a named Chromium instance over CDP.

Registers the ``browser_profile`` tool (plus ``/browser-profile``) and a public
``BrowserProvider`` backend selected by ``browser.cloud_provider: chrome-profiles``.
Switching a profile persists it in the plugin's own settings; the provider hands
that profile's CDP URL to Hermes per task, so every browser surface —
``browser_exec``, the built-in ``browser_*`` tools, ``browser_vault_*`` — inherits
that browser's cookies and logged-in sessions. Session lifecycle, CDP supervisor
attach and per-task cleanup are the host's, under the public provider contract.

v3 is public-API only: no ``tools.browser_session_*`` overrides, no
``hermes_cli.browser_connect`` (see issue #6; the helper subset the plugin needs
now lives in ``browsers.py``, with the full-parity set requested upstream in
NousResearch/hermes-agent#162657).

Credits: the single-instance-lock failure mode handled by the holder probe was
diagnosed by github.com/LaansDole in a fork of v1.
"""

from __future__ import annotations

import json
import logging

try:
    from . import provider as _p      # package load (real host discovery)
except ImportError:                   # flat load: doctor probe, spec_from_file_location tests
    import provider as _p

logger = logging.getLogger(__name__)

PLUGIN_ID = _p.PLUGIN_ID

_SCHEMA = {
    "name": "browser_profile",
    "description": (
        "Switch Hermes' browser tasks to a named Chromium-family browser over CDP, so they "
        "inherit that browser's cookies and logged-in sessions. Requires browser.cloud_provider: "
        "chrome-profiles in config.yaml. Local profiles are launched on demand; remote profiles "
        "must already be listening. The switch takes effect on the next browser task. Call with "
        "no arguments to list profiles and see which one is active. Call with disconnect=true "
        "to release the active profile."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Profile name to switch to. Omit to list profiles."},
            "disconnect": {"type": "boolean", "description": "Release the active profile instead of switching."},
        },
        "required": [],
    },
}


def _tool_payload(args: dict) -> dict:
    """The tool's JSON result (also feeds the slash renderer)."""
    if args.get("disconnect"):
        return json.loads(_p.disconnect())
    name = str(args.get("name") or "").strip()
    if not name:
        return _p.listing()
    return json.loads(_p.switch(name))


def browser_profile(args: dict, **kwargs) -> str:
    """Switch the agent's browser tasks to a named Chromium instance via CDP."""
    try:
        return json.dumps(_tool_payload(args or {}))
    except Exception as e:  # handlers must never raise into tool dispatch
        logger.exception("browser_profile failed")
        return json.dumps({"error": f"browser_profile failed: {e}"})


def _slash(raw_args: str) -> str:
    """``/browser-profile [name|off]`` — same logic, human-readable output."""
    arg = (raw_args or "").strip()
    payload = _tool_payload({"disconnect": True} if arg in ("off", "disconnect", "none")
                            else {"name": arg})
    if "profiles" in payload:
        if not payload["profiles"]:
            return payload.get("hint") or "No browser profiles configured."
        lines = [f"Active: {payload['active'] or '(none)'}"]
        for entry in payload["profiles"]:
            if "error" in entry:
                lines.append(f"  ✗ {entry['name']} — {entry['error']}")
                continue
            mark = "●" if entry["active"] else ("○" if entry["reachable"] else "·")
            where = entry.get("host") or entry.get("browser")
            lines.append(f"  {mark} {entry['name']} — {entry['kind']} {where} :{entry['port']}")
        return "\n".join(lines)
    return payload.get("message") or payload.get("error") or json.dumps(payload)


def register(ctx):
    """Hermes plugin entry point."""
    from agent.browser_provider import BrowserProvider  # public whole module

    class _Provider(_p.ChromeProfilesProvider, BrowserProvider):
        """Meet the public ABC without provider.py importing core at module load."""

    provider = _Provider(ctx)
    ctx.register_browser_provider(provider)
    ctx.register_tool(
        name="browser_profile",
        toolset="chrome_profiles",
        schema=_SCHEMA,
        handler=browser_profile,
        description="Switch browser tasks to a named Chromium profile via CDP",
        emoji="\U0001f500",
    )
    ctx.register_command("browser-profile", handler=_slash, args_hint="[name|off]",
                         description="Switch browser tasks to a named Chromium profile via CDP.")
    # on_unload also covers plugin reload, which a bare atexit handler misses.
    ctx.on_unload(_p.terminate_launched)
    logger.info("chrome-profiles loaded (%d profile(s) configured)", len(_p.profiles()))


# --------------------------------------------------------------------------- #
# self-check: python __init__.py (launches nothing)
# --------------------------------------------------------------------------- #

def _demo() -> None:
    """Exercise config resolution and the error branches against the real helpers."""
    import os
    import subprocess
    import sys
    import tempfile

    ok, err = _p.resolve("remote-box", {"host": "10.0.0.5", "port": 9222})
    assert err is None and ok["remote"] and ok["url"] == "http://10.0.0.5:9222", (ok, err)

    for bad in ({"port": 0}, {"port": "9222"}, {"port": True}, {}):
        assert _p.resolve("x", bad)[0] is None, bad

    assert "unknown browser" in _p.resolve("x", {"port": 9250, "browser": "firefox"})[1]

    installed = _p.browsers.first_installed()
    if installed:
        spec, err = _p.resolve("work", {"port": 9250, "browser": installed})
        assert err is None, err
        assert spec["data_dir"] == _p.default_data_dir("work"), spec["data_dir"]
        assert spec["binary"] and os.path.isfile(spec["binary"]), spec
        # a browser's own default dir must be refused, whichever browser owns it
        clash = _p.resolve("boom", {"port": 9250, "browser": installed,
                                    "data_dir": _p.browsers.default_profile_dir(installed)})
        assert clash[0] is None and "use_real_profile" in clash[1], clash
        # explicit headless beats the display heuristic, both ways
        assert _p.resolve("h", {"port": 9250, "browser": installed, "headless": True})[0]["headless"]
        assert not _p.resolve("h", {"port": 9250, "browser": installed, "headless": False})[0]["headless"]
    else:
        print("skip: no Chromium-family browser installed, local-profile checks not run")

    assert _p.resolve("x", {"port": 9250, "browser": installed or "chrome",
                            "binary": "/nope/chrome"})[0] is None

    # holder probe: no holder for a dir nothing runs on, and the binding rule is
    # browser identity + exact user-data-dir, never a bare path mention.
    with tempfile.TemporaryDirectory() as tmp:
        assert _p.holder_of(tmp) is None, "unheld dir reported a holder"
        fake = subprocess.Popen([sys.executable, "-c",
                                 f"import time; time.sleep(30)  # chrome --user-data-dir={tmp}"])
        try:
            assert _p.holder_of(tmp) is None, "probe matched a non-browser process"
        finally:
            fake.terminate()
            fake.wait(timeout=5)

    print("chrome-profiles self-check OK")


if __name__ == "__main__":
    _demo()
