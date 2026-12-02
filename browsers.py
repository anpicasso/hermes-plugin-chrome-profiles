"""Chromium-family discovery and CDP probing, with no Hermes-internal imports.

v2 delegated these mechanics to the host's ``hermes_cli.browser_connect`` (private);
v3 must be public-API only (issue #6), so the small subset the plugin needs lives
here: family validation, executable lookup, real-profile-dir clash guard, CDP
readiness probing, port-squatter check and the single-instance-lock holder probe.

Scope note: this is a deliberately SIMPLIFIED copy of the host's knowledge — no
OS default-browser detection (no xdg-settings / LaunchServices / registry
walking), no snap/Flatpak profile paths, no Beta/Dev/Canary channel tables. The
full-parity helpers stay in core; publicizing them is requested upstream
(NousResearch/hermes-agent#162657). When that lands, this module shrinks back to
delegating. `ponytail:` the missing coverage is a documented narrowing, not a bug.
"""

from __future__ import annotations

import os
import platform
import shutil
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterable, Iterator

# Loopback literals, IPv4 first: some setups hand 127.0.0.1 and [::1] to different
# processes, so a probe that only tries IPv4 can miss the browser entirely.
_LOOPBACK_PROBE_HOSTS = ("127.0.0.1", "[::1]")
_LOOPBACK_SOCKET_HOSTS = ("127.0.0.1", "::1")


class BrowserFamily:
    """One Chromium-family product's launch/profile locations."""

    def __init__(self, key: str, *, mac_app: str, mac_profile: tuple[str, ...],
                 win_bins: tuple[str, ...], win_install: tuple[tuple[str, ...], ...],
                 win_profile: tuple[str, ...], linux_bins: tuple[str, ...],
                 linux_paths: tuple[str, ...], linux_profile: str) -> None:
        self.key = key
        self.mac_app = mac_app
        self.mac_profile = mac_profile
        self.win_bins = win_bins
        self.win_install = win_install
        self.win_profile = win_profile
        self.linux_bins = linux_bins
        self.linux_paths = linux_paths
        self.linux_profile = linux_profile

    @property
    def process_names(self) -> tuple[str, ...]:
        """Fragments identifying this family's processes (holder probe binding)."""
        bins = {name.rsplit(".exe", 1)[0].lower() for name in
                (*self.linux_bins, *self.win_bins, os.path.basename(self.mac_app).lower())}
        words = " ".join(bins).split("-") + [b.replace("-", " ") for b in bins]
        return tuple({w for w in words if len(w) > 3})


_FAMILIES = (
    BrowserFamily(
        "chrome", mac_app="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        mac_profile=("Google", "Chrome"), win_bins=("chrome.exe", "chrome"),
        win_install=(("Google", "Chrome", "Application", "chrome.exe"),),
        win_profile=("Google", "Chrome", "User Data"),
        linux_bins=("google-chrome", "google-chrome-stable"),
        linux_paths=("/opt/google/chrome/chrome", "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable"),
        linux_profile="google-chrome"),
    BrowserFamily(
        "chromium", mac_app="/Applications/Chromium.app/Contents/MacOS/Chromium",
        mac_profile=("Chromium",), win_bins=("chromium.exe", "chromium"),
        win_install=(("Chromium", "Application", "chrome.exe"),
                     ("Chromium", "Application", "chromium.exe")),
        win_profile=("Chromium", "User Data"),
        linux_bins=("chromium-browser", "chromium"),
        linux_paths=("/usr/bin/chromium-browser", "/usr/bin/chromium"),
        linux_profile="chromium"),
    BrowserFamily(
        "brave", mac_app="/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        mac_profile=("BraveSoftware", "Brave-Browser"), win_bins=("brave.exe", "brave"),
        win_install=(("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),),
        win_profile=("BraveSoftware", "Brave-Browser", "User Data"),
        linux_bins=("brave-browser", "brave-browser-stable", "brave"),
        linux_paths=("/usr/bin/brave-browser", "/usr/bin/brave-browser-stable", "/usr/bin/brave",
                     "/snap/bin/brave", "/opt/brave.com/brave/brave-browser", "/opt/brave.com/brave/brave"),
        linux_profile="BraveSoftware/Brave-Browser"),
    BrowserFamily(
        "brave-origin", mac_app="/Applications/Brave Origin.app/Contents/MacOS/Brave Origin",
        mac_profile=("BraveSoftware", "Brave-Origin"), win_bins=("brave-origin.exe", "brave-origin"),
        win_install=(("BraveSoftware", "Brave-Origin", "Application", "brave.exe"),
                     ("BraveSoftware", "Brave-Origin", "Application", "brave-origin.exe")),
        win_profile=("BraveSoftware", "Brave-Origin", "User Data"),
        linux_bins=("brave-origin", "brave-origin-nightly"),
        linux_paths=("/usr/bin/brave-origin", "/opt/brave.com/brave-origin/brave-origin",
                     "/opt/brave.com/brave-origin-nightly/brave-origin"),
        linux_profile="BraveSoftware/Brave-Origin"),
    BrowserFamily(
        "edge", mac_app="/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        mac_profile=("Microsoft Edge",), win_bins=("msedge.exe", "msedge"),
        win_install=(("Microsoft", "Edge", "Application", "msedge.exe"),),
        win_profile=("Microsoft", "Edge", "User Data"),
        linux_bins=("microsoft-edge", "microsoft-edge-stable", "msedge"),
        linux_paths=("/usr/bin/microsoft-edge", "/usr/bin/microsoft-edge-stable",
                     "/opt/microsoft/msedge/microsoft-edge", "/opt/microsoft/msedge/msedge"),
        linux_profile="microsoft-edge"),
)
FAMILIES: dict[str, BrowserFamily] = {b.key: b for b in _FAMILIES}


def known_browser(key: str) -> bool:
    return key in FAMILIES


def first_installed(system: str | None = None) -> str | None:
    """First installed family in launch-candidate order (replaces host default-detection)."""
    for family in _FAMILIES:
        if executable(family.key, system):
            return family.key
    return None


def _first_present(paths: Iterable[str]) -> str | None:
    return next((p for p in paths if p and os.path.isfile(p)), None)


def executable(browser: str, system: str | None = None) -> str | None:
    """First present executable for ``browser``, else None."""
    family = FAMILIES.get(browser)
    if family is None:
        return None
    system = system or platform.system()
    if system == "Darwin":
        return family.mac_app if os.path.isfile(family.mac_app) else None
    if system == "Windows":
        bases = [os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                 os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                 os.environ.get("LOCALAPPDATA", os.path.expandvars(r"%USERPROFILE%\AppData\Local"))]
        return _first_present(os.path.join(base, *parts) for base in bases for parts in family.win_install)
    found = next(filter(None, map(shutil.which, family.linux_bins)), None)
    return found or _first_present(family.linux_paths)


def default_profile_dir(browser: str, system: str | None = None) -> str | None:
    """The family's own default user-data-dir (clash guard), or None when unknown.

    Chromium >=136 refuses remote debugging there and a running browser holds the
    lock, so a configured data_dir equal to this path must be refused.
    """
    family = FAMILIES.get(browser)
    if family is None:
        return None
    system = system or platform.system()
    home = os.path.expanduser("~")
    if system == "Darwin":
        return os.path.join(home, "Library", "Application Support", *family.mac_profile)
    if system == "Windows":
        local = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        return os.path.join(local, *family.win_profile)
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    return os.path.join(config, *family.linux_profile.split("/"))


def _tcp_open(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def cdp_ready(url: str, timeout: float = 1.0) -> bool:
    """True when ``url`` answers a CDP discovery request (no proxy: loopback only)."""
    parsed = urllib.parse.urlparse(url if "://" in url else f"http://{url}")
    try:
        port = parsed.port or (443 if parsed.scheme in {"https", "wss"} else 80)
    except ValueError:
        return False
    scheme = {"ws": "http", "wss": "https"}.get(parsed.scheme, parsed.scheme)
    if scheme not in {"http", "https"} or not parsed.netloc:
        return False
    root = f"{scheme}://{parsed.netloc}".rstrip("/")
    # A plain-opener on purpose: getproxies() must never route a loopback probe.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for probe in (f"{root}/json/version", f"{root}/json"):
        try:
            with opener.open(probe, timeout=timeout) as response:
                if 200 <= getattr(response, "status", 200) < 300:
                    return True
        except (urllib.error.URLError, OSError, ValueError):
            continue
    return False


def discover_local_cdp(port: int, timeout: float = 1.0) -> str | None:
    """First loopback URL (IPv4 then IPv6) speaking CDP on ``port``, else None."""
    urls = (f"http://{host}:{port}" for host in _LOOPBACK_PROBE_HOSTS)
    return next((url for url in urls if cdp_ready(url, timeout=timeout)), None)


def port_in_use(port: int, timeout: float = 0.5) -> bool:
    """True when either loopback accepts TCP on ``port`` (CDP or not)."""
    return any(_tcp_open(host, port, timeout) for host in _LOOPBACK_SOCKET_HOSTS)


def _holder_scan_psutil(data_dir: str, norm: str) -> Iterator[tuple[int, str]]:
    try:
        import psutil
    except ImportError:
        return
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            cmd = proc.info.get("cmdline") or []
            joined = " ".join(cmd)
        except Exception:  # psutil races: process may vanish mid-iteration
            continue
        yield from _holder_match(proc.pid, name or os.path.basename(cmd[0]) if cmd else "", joined, data_dir, norm)


def _holder_match(pid: int, name: str, joined: str, data_dir: str, norm: str) -> Iterator[tuple[int, str]]:
    """Yield ``(pid, describe)`` when the process is a Chromium-family binary holding ``data_dir``.

    Binding requires BOTH a browser-identity name fragment AND the exact user-data-dir
    in the cmdline, so an unrelated process that merely mentions the path is ignored.
    """
    if not any(fragment in name for fragment in
               (fragment for family in FAMILIES.values() for fragment in family.process_names)):
        return
    if norm in os.path.normcase(os.path.normpath(joined)) or f"--user-data-dir={data_dir}".lower() in joined.lower():
        yield pid, f"pid {pid} ({name or 'browser'})"


def _holder_scan_proc(data_dir: str, norm: str) -> Iterator[tuple[int, str]]:
    """Linux fallback without psutil: /proc cmdline scan (same binding rule)."""
    try:
        pids = os.listdir("/proc")
    except OSError:
        return
    for entry in pids:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        cmd = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        if not cmd:
            continue
        name = os.path.basename(cmd[0]).lower()
        joined = " ".join(cmd)
        yield from _holder_match(int(entry), name, joined, data_dir, norm)


def holder_of(data_dir: str) -> str | None:
    """Describe a running Chromium holding ``data_dir``, else None.

    Chromium's single-instance lock silently absorbs a second launch against a
    held user-data-dir: the new debug port never binds and the launch times out
    with nothing to point at. Detected up front so the error is actionable.
    """
    norm = os.path.normcase(os.path.normpath(data_dir))
    found = next(_holder_scan_psutil(data_dir, norm), None)
    if found is None:
        found = next(_holder_scan_proc(data_dir, norm), None)
    return found[1] if found else None


def launch(binary: str, port: int, data_dir: str, extra_flags: tuple[str, ...],
           headless: bool, profile_directory: str) -> tuple[Any, str]:
    """Launch one browser and return ``(Popen, stderr_log_path)``; raises on spawn failure.

    The caller owns the process: it polls CDP readiness itself (so an exited
    browser is reported with the log tail) and terminates it on unload.
    """
    os.makedirs(data_dir, exist_ok=True)
    argv = [binary, f"--user-data-dir={data_dir}", f"--remote-debugging-port={port}",
            *extra_flags]
    if profile_directory:
        argv.append(f"--profile-directory={profile_directory}")
    if headless:
        argv.append("--headless=new")
    log_path = os.path.join(data_dir, "hermes-launch.log")
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=log,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    return proc, log_path


def log_tail(path: str, lines: int = 3) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            content = handle.read().strip().splitlines()
    except OSError:
        return "(no launch log)"
    return " | ".join(content[-lines:]) or "(empty launch log)"
