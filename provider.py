"""BrowserProvider plugin backend + the profile-spec mechanics it and the tool share.

Public contract only: ``agent.browser_provider.BrowserProvider`` (public whole
module) and ``hermes_constants``. The provider is selected by
``browser.cloud_provider: chrome-profiles``; the ``browser_profile`` tool switches
the ACTIVE PROFILE through the plugin's own settings (``ctx.set_config``), which
``create_session`` re-reads on every call — no host caches involved.

Session contract notes (why the no-ops are correct):
- ``close_session`` returns True without touching anything: a profile browser is
  the user's long-lived browser, not a rented cloud session. Termination happens
  in ``terminate_launched`` (wired to ``ctx.on_unload``).
- ``emergency_cleanup`` is the same no-op: atexit teardown kills the launched
  browsers via the same path.
- The host resolves the returned (possibly HTTP-discovery) ``cdp_url`` itself via
  ``/json/version``, so this module never has to build a websocket URL.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

try:
    from . import browsers            # package load (real host discovery)
except ImportError:                   # flat load: doctor probe, spec_from_file_location tests
    import browsers
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

PLUGIN_ID = "chrome-profiles"
PROVIDER_NAME = "chrome-profiles"
DISPLAY_NAME = "Chrome Profiles"

# Chromium flags for a Hermes-launched profile browser, minus --no-startup-window
# (a profile browser is usually meant to be visible).
_LAUNCH_FLAGS = (
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-hang-monitor",
    "--disable-prompt-on-repost",
    "--disable-features=Translate",
)

# profile name -> Popen of a browser WE launched (terminated on unload).
_launched: Dict[str, subprocess.Popen] = {}
# profile name -> launch lock. Two concurrent switches must not both launch.
_locks: Dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


class ConfigUnavailable(RuntimeError):
    """The plugin context is gone (unloaded); config cannot be re-read."""


def _ctx() -> Any:
    if _current_ctx is None:
        raise ConfigUnavailable("chrome-profiles is not loaded")
    return _current_ctx


_current_ctx: Any = None


def _config(key: str, default: Any) -> Any:
    return _ctx().get_config(key, default)


def _settings_fallback() -> Dict[str, Any]:
    """Read-only legacy plugin-directory ``config.yaml`` (pre-1.2 location).

    That file sits inside the installed snapshot and ``--force`` reinstalls wipe
    it, so it is a fallback only; the live location is the Hermes profile's own
    ``config.yaml`` under ``plugins.entries``.
    """
    path = Path(__file__).parent / "config.yaml"
    if not path.is_file():
        return {}
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:  # a broken legacy file must not break discovery
        logger.warning("could not read legacy %s: %s", path, e)
        return {}
    profiles = data.get("profiles")
    return profiles if isinstance(profiles, dict) else {}


def profiles() -> Dict[str, Dict[str, Any]]:
    """Configured profiles, read fresh on every call (edit config, no restart)."""
    configured = _config("profiles", None)
    if not isinstance(configured, dict) or not configured:
        configured = _settings_fallback()
    return {str(k): v for k, v in configured.items() if isinstance(v, dict)}


def active_profile() -> str:
    value = _config("active_profile", "")
    return value if isinstance(value, str) else ""


def default_data_dir(name: str) -> str:
    """Per-profile user-data-dir under HERMES_HOME. Deliberately NOT a browser's own
    default dir: Chromium >=136 refuses remote debugging there."""
    return str(Path(get_hermes_home()) / "browser-profiles" / name)


def resolve(name: str, cfg: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Normalize one profile entry into a launch/connect spec, or an error string.

    ``host`` present => remote (never launched). Otherwise local: ``browser``
    defaults to the first installed Chromium-family binary, ``data_dir`` to a
    dedicated dir under HERMES_HOME.
    """
    port = cfg.get("port")
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        return None, f"profile '{name}': 'port' must be an integer 1-65535 (got {port!r})"

    host = str(cfg.get("host") or "").strip()
    if host:
        return {"name": name, "remote": True, "host": host, "port": port,
                "url": f"http://{host}:{port}"}, None

    browser = str(cfg.get("browser") or cfg.get("browser_type") or "").strip().lower()
    if browser in ("", "auto"):
        browser = browsers.first_installed() or "chrome"
    if not browsers.known_browser(browser):
        return None, (f"profile '{name}': unknown browser {browser!r} "
                      f"(known: {', '.join(browsers.FAMILIES)})")

    binary = cfg.get("binary") or browsers.executable(browser)
    if binary:
        binary = os.path.expanduser(str(binary))
    if not binary or not os.path.isfile(binary):
        return None, (f"profile '{name}': no executable found for '{browser}'"
                      + (f" at {binary}" if binary else "")
                      + ". Install it, or set 'binary' to its absolute path.")

    data_dir = os.path.expanduser(str(cfg.get("data_dir") or "")) or default_data_dir(name)
    if (clash := default_dir_clash(data_dir)):
        return None, f"profile '{name}': {clash}"

    return {"name": name, "remote": False, "browser": browser, "binary": binary,
            "port": port, "data_dir": data_dir,
            "profile_directory": str(cfg.get("profile_directory") or "").strip(),
            "headless": headless(cfg), "url": None}, None


def default_dir_clash(data_dir: str) -> Optional[str]:
    """Refuse a data_dir that IS a browser's own default profile dir.

    Chromium >=136 (Google builds) rejects remote debugging on the default
    user-data-dir, and a running browser holds it via SingletonLock — the launch
    would fail or, worse, silently attach to nothing. Hermes already solves
    "browse as my real logged-in self" by snapshotting that profile.
    """
    target = os.path.realpath(data_dir)
    for key in browsers.FAMILIES:
        real = browsers.default_profile_dir(key)
        if real and os.path.realpath(real) == target:
            return (f"{data_dir} is {key}'s own default profile directory. Chromium >=136 refuses "
                    "remote debugging there and your running browser holds the lock. To browse as "
                    "your real logged-in self, use Hermes' built-in real-profile support instead: "
                    "set browser.use_real_profile: true in config.yaml (it snapshots the profile and "
                    "launches on the copy). For an isolated profile, drop 'data_dir' and this plugin "
                    "will use a dedicated directory.")
    return None


def holder_of(data_dir: str) -> Optional[str]:
    return browsers.holder_of(data_dir)


def headless(cfg: Dict[str, Any]) -> bool:
    """Explicit per-profile ``headless`` wins; otherwise headed, except on a
    display-less Linux host where a headed launch would die."""
    if "headless" in cfg:
        return bool(cfg["headless"])
    has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return sys.platform.startswith("linux") and not has_display


def _lock(name: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(name, threading.Lock())


def launch_timeout() -> float:
    try:
        return max(1.0, float(_config("launch_timeout", 20)))
    except (TypeError, ValueError):
        return 20.0


def reachable(spec: Dict[str, Any]) -> Optional[str]:
    """Live CDP URL for a spec, or None."""
    if spec["remote"]:
        return spec["url"] if browsers.cdp_ready(spec["url"], timeout=1.0) else None
    return browsers.discover_local_cdp(spec["port"], timeout=1.0)


def launch(spec: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Launch the profile's browser and wait for CDP. Returns ``(cdp_url, error)``."""
    name, port, data_dir = spec["name"], spec["port"], spec["data_dir"]
    if (holder := holder_of(data_dir)):
        return None, (f"a browser is already running on {data_dir} ({holder}), and Chromium's "
                      "single-instance lock would silently swallow this launch — the debug port "
                      "would never bind. Quit that browser, or give this profile its own "
                      "'data_dir'. Note --profile-directory does NOT avoid this: the lock covers "
                      "the whole user-data-dir, not one profile inside it.")
    try:
        proc, log_path = browsers.launch(
            spec["binary"], port, data_dir, _LAUNCH_FLAGS,
            headless=spec["headless"], profile_directory=spec["profile_directory"])
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"could not launch {spec['browser']} for '{name}': {e}"
    _launched[name] = proc
    logger.info("chrome-profiles: launched %s for '%s' on port %d (%s)",
                spec["browser"], name, port, data_dir)

    deadline = time.monotonic() + launch_timeout()
    while time.monotonic() < deadline:
        if (url := browsers.discover_local_cdp(port, timeout=1.0)):
            return url, None
        if proc.poll() is not None:
            return None, (f"{spec['browser']} exited during startup for '{name}': "
                          f"{browsers.log_tail(log_path)}")
        time.sleep(0.25)
    return None, (f"{spec['browser']} did not expose CDP on port {port} for '{name}' within "
                  f"{launch_timeout():.0f}s: {browsers.log_tail(log_path)}")


def ensure_cdp(spec: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Live CDP URL for ``spec``, launching a local browser on demand."""
    with _lock(spec["name"]):
        url = reachable(spec)
        if url is None and spec["remote"]:
            return None, (f"remote profile '{spec['name']}' is not answering CDP at "
                          f"{spec['host']}:{spec['port']}")
        if url is None:
            if browsers.port_in_use(spec["port"], timeout=0.5):
                return None, (
                    f"port {spec['port']} for '{spec['name']}' is held by something that is not a "
                    "CDP endpoint (another app, or a browser started without "
                    "--remote-debugging-port). Free the port or pick another.")
            url, err = launch(spec)
            if url is None:
                return None, err
        return url, None


def terminate_launched() -> None:
    """Terminate every browser this plugin launched (unload / process exit)."""
    for name, proc in list(_launched.items()):
        _launched.pop(name, None)
        if proc.poll() is not None:
            continue
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        except OSError as e:
            logger.debug("could not terminate browser for '%s': %s", name, e)


class ChromeProfilesProvider:
    """Implements the public browser-provider contract; subclassed onto the public
    ``agent.browser_provider.BrowserProvider`` ABC at registration time (keeps the
    core import out of module load so doctor's probe stays cheap).

    Selected by ``browser.cloud_provider: chrome-profiles``.
    """

    def __init__(self, ctx: Any) -> None:
        # Capture the live context: is_available/create_session run long after
        # register() and re-read config through it on every call.
        global _current_ctx
        _current_ctx = ctx
        self._ctx = ctx

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    @property
    def display_name(self) -> str:
        return DISPLAY_NAME

    def is_available(self) -> bool:
        """Cheap: no network, no launch. Availability is "the plugin is loaded";
        per-profile errors surface from create_session with their reason."""
        return _current_ctx is not None

    def create_session(self, task_id: str) -> dict[str, Any]:
        """Return the session-metadata contract for the ACTIVE profile.

        Re-reads ``active_profile`` every call, so a ``browser_profile`` switch
        applies from the next browser task without touching host caches. With no
        active profile this raises (the host then falls back to its local engine),
        which is exactly what "disconnect" means here.
        """
        name = active_profile()
        if not name:
            raise RuntimeError(
                "no chrome-profiles profile is active. Call browser_profile(name='<profile>') "
                "to switch, or set browser.cloud_provider to another backend.")
        spec, err = resolve(name, profiles().get(name, {}))
        if spec is None:
            raise RuntimeError(f"profile '{name}' is misconfigured: {err}")
        url, url_err = ensure_cdp(spec)
        if url is None:
            raise RuntimeError(f"could not reach profile '{name}': {url_err}")
        return {
            "session_name": f"chrome-profiles-{name}",
            "bb_session_id": f"cp-{name}-{spec['port']}",
            "cdp_url": url,
            "features": {},
        }

    def close_session(self, session_id: str) -> bool:
        """No-op by contract: the browser is the user's long-lived profile browser.

        Termination belongs to ``terminate_launched`` (``ctx.on_unload``), not to
        per-task session cleanup.
        """
        return True

    def emergency_cleanup(self, session_id: str) -> None:
        """No-op: same ownership as ``close_session``; never raises."""
        return None


def listing() -> Dict[str, Any]:
    """Model-facing profile list with the active profile from plugin settings."""
    live = active_profile()
    entries = []
    for name, cfg in profiles().items():
        spec, err = resolve(name, cfg)
        if spec is None:
            entries.append({"name": name, "error": err})
            continue
        url = reachable(spec)
        entries.append({
            "name": name,
            "kind": "remote" if spec["remote"] else "local",
            "port": spec["port"],
            "reachable": url is not None,
            "active": bool(live) and name == live and url is not None,
            **({"host": spec["host"]} if spec["remote"]
               else {"browser": spec["browser"], "data_dir": spec["data_dir"]}),
        })
    return {"profiles": entries, "active": live or None,
            "hint": ("No profiles configured. Add them under plugins.entries."
                     f"{PLUGIN_ID}.settings.profiles in config.yaml — see the plugin README.")
            if not entries else None}


def switch(name: str) -> str:
    """Point browser tasks at ``name`` (launching on demand) and persist it.

    The switch itself only validates and launches; the provider reads the
    persisted setting per session, so the change applies on the next task.
    """
    if name not in profiles():
        return json.dumps({"error": f"unknown profile {name!r}",
                           "available": sorted(profiles()) or None})
    spec, err = resolve(name, profiles()[name])
    if spec is None:
        return json.dumps({"error": err, "profile": name})
    url, url_err = ensure_cdp(spec)
    if url is None:
        return json.dumps({"error": url_err, "profile": name, "port": spec["port"]})
    self_ctx = _ctx()
    self_ctx.set_config("active_profile", name)
    return json.dumps({
        "success": True, "profile": name, "cdp_url": url,
        "kind": "remote" if spec["remote"] else "local",
        "launched": name in _launched,
        "message": (f"Browser tasks now drive '{name}' at {url} (takes effect on the next "
                    "browser task). This browser is user-visible and may hold logged-in "
                    "sessions — avoid closing tabs or navigating away from work the user "
                    "cares about."),
    })


def disconnect() -> str:
    """Clear the active profile; the host falls back to its local engine."""
    if not active_profile():
        return json.dumps({"success": True, "message": "No profile was active."})
    _ctx().set_config("active_profile", "")
    return json.dumps({"success": True, "message": (
        "Released the active profile. Browser tasks fall back to Hermes' local engine "
        "(or whatever browser.cloud_provider resolves) from the next task.")})
