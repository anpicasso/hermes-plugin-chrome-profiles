# hermes-plugin-chrome-profiles

Point Hermes' browser tasks at a named Chromium-family browser over CDP, so the agent
inherits that browser's cookies and logged-in sessions.

Adds the `browser_profile` tool, the `/browser-profile` slash command, and a public
BrowserProvider backend (`chrome-profiles`).

## How it works

Set the backend once in your Hermes profile's `config.yaml`:

```yaml
browser:
  cloud_provider: chrome-profiles
```

The registered provider hands Hermes the active profile's CDP endpoint per task, so
**every** browser surface drives that browser:

- `browser_exec` (Browser Use CLI backend)
- the built-in `browser_navigate` / `browser_click` / `browser_snapshot` / `browser_vision` tools
- `browser_vault_fill` and friends (the host attaches the CDP supervisor for you)

Switching profiles (`browser_profile(name="work")`) persists the choice in the plugin's
settings and takes effect from the **next browser task** — a running task is never
hijacked mid-flight. Session creation, lifecycle and per-task cleanup belong to the
host under the public provider contract; a browser this plugin launched is terminated
on plugin unload.

With no profile active, the next browser task falls back to Hermes' local engine
(the provider raises, and the session layer's documented local fallback runs).

## Requirements

- **Hermes >= 0.23.1.** v3 is public-API only (`agent.browser_provider` exists and is
  public since 0.23.1) — there is no upper version bound and no private seam to break
  (issue #6).
- A Chromium-family browser: Chrome, Chromium, Brave, Brave Origin, or Edge.
  Firefox and Camofox have no CDP surface and are not supported.
- `browser.backend: off` is fine, `browser-use` is fine — the provider only engages
  when it is the resolved cloud backend. Leaving `browser.cdp_url` unset is still
  recommended: a stale value there looks like a connected browser to anything that
  reads config directly.

## Configuration

Profiles live in your Hermes profile's `config.yaml`, not in the plugin directory
(a reinstall replaces the plugin snapshot):

```yaml
plugins:
  entries:
    chrome-profiles:
      settings:
        launch_timeout: 20        # optional, seconds
        profiles:
          work:
            port: 9250           # required

          uni:
            port: 9251
            browser: edge        # chrome | chromium | brave | brave-origin | edge
            headless: false

          scraper:
            port: 9252
            headless: true

          box:
            host: 192.168.1.100  # any 'host' => remote, never launched
            port: 9222
```

Edits are picked up on the next call — no restart.

### Profile fields

| Field | Required | Meaning |
|---|---|---|
| `port` | yes | Remote-debugging port. |
| `host` | — | Set it to make the profile **remote**: reachability is checked, nothing is launched. |
| `browser` | — | Which Chromium family binary. Default: the first installed family (see the note below). |
| `binary` | — | Absolute path, overriding `browser` detection. |
| `data_dir` | — | User-data-dir. Default: `~/.hermes/browser-profiles/<name>`. |
| `profile_directory` | — | Profile *inside* the data dir (`Default`, `Profile 2`). |
| `headless` | — | Default: headed, except on a display-less Linux host where a headed launch would die. |

**Default-family narrowing (v3).** v2 read the system default browser through the
host's private `hermes_cli.browser_connect` (xdg-settings, LaunchServices, Windows
registry). v3 must be public-API only, so an unset `browser` now resolves to the
**first installed** family instead, and Beta/Dev/Canary channels are not specially
detected — set `browser` or `binary` explicitly if several families are installed.
The full-parity helpers are requested upstream in
[NousResearch/hermes-agent#162657](https://github.com/NousResearch/hermes-agent/issues/162657);
when they become public, this narrowing is removed.

### `data_dir` and your everyday browser

Pointing `data_dir` at a browser's own default profile is **refused**. Chromium \u2265136
(Google builds) reject remote debugging on the default user-data-dir, and your
running browser holds it via `SingletonLock` — the launch fails or attaches to nothing.

To browse as your real logged-in self, use Hermes' built-in support instead, which
snapshots the profile and launches on the copy:

```yaml
browser:
  use_real_profile: true
```

This plugin is for *dedicated* profiles: separate work/personal/scraper identities you
log into once, plus remote browsers on other machines.

### One browser per `data_dir`

Chromium's single-instance lock is per user-data-dir. Launching a second browser against
a directory another process already holds is **silently absorbed** — the new
`--remote-debugging-port` is ignored, a tab just opens in the existing process, and the
port never binds. `--profile-directory` does not escape this; the lock covers the whole
user-data-dir, not one profile inside it.

The plugin detects the holder before launching and fails immediately, naming the PID,
instead of burning `launch_timeout` on a browser that will never appear. Give each
profile its own `data_dir` (the default already does), or quit the holder first.

*This failure mode was diagnosed by [LaansDole](https://github.com/LaansDole).*

## Usage

```
browser_profile()                        # list profiles, show which is active
browser_profile(name="work")             # switch (launches on demand, persists)
browser_profile(disconnect=True)         # release the active profile
```

```
/browser-profile          # list
/browser-profile work     # switch
/browser-profile off      # release
```

## Installation

```
hermes plugins install anpicasso/hermes-plugin-chrome-profiles
```

Then add the `profiles` block and `browser.cloud_provider: chrome-profiles` to
`config.yaml` (see above). Current Hermes loads the plugin during `install`/`enable`
and reloads the running gateway; if the installer reports `restart_required`, run the
gateway restart command it prints.

## Notes

- Browsers this plugin launched are terminated on plugin unload / reload. A browser that
  was already listening on the port is left alone.
- A port held by a non-CDP process is reported as an error rather than fought over.
- The launched browser is user-visible and may hold live logins; the tool result says so,
  so the agent avoids closing tabs or navigating away from the user's work.
- The plugin imports no private Hermes modules; `hermes plugins validate` reports no
  rule-9 imports (the v2 release did — see issue #6 and the v2.0.2 bound).

## Credits and fork history

The single-instance-lock failure mode (a second launch against a held `data_dir`
being silently absorbed) was diagnosed by
[LaansDole](https://github.com/LaansDole/hermes-plugin-chrome-profiles). The fork
also proposed falling back to the browser's real default user-data-dir when only
`profile_directory` is set; that is deliberately **not** restored: Chromium \u2265136
refuse remote debugging on the default directory and the running browser holds
`SingletonLock`, so the clash guard rejects it and points at
`browser.use_real_profile: true` instead.

This plugin was rebuilt on Hermes 0.23.1's public seams, and v3 is public-API only.
No code from the v1-era forks below was merged as-is; the PRs are kept for the record.

| PR | Fork | Outcome | v3 equivalent |
|---|---|---|---|
| [#2](https://github.com/anpicasso/hermes-plugin-chrome-profiles/pull/2) | [LaansDole @ `07427b6`](https://github.com/LaansDole/hermes-plugin-chrome-profiles/commit/07427b6e2fd2063553b4d03046dee73b2ddc747e) | Closed unmerged; v1-only patch | Brave/Brave Origin live in the plugin's own `browsers.py` family table (`chromium_executable` and richer OS detection are requested upstream in [#162657](https://github.com/NousResearch/hermes-agent/issues/162657)); `_launch()` creates `data_dir` before opening its log and appends `--profile-directory`. |
| [#3](https://github.com/anpicasso/hermes-plugin-chrome-profiles/pull/3) | [webbrain-one @ `c4ceb5e`](https://github.com/webbrain-one/hermes-plugin-chrome-profiles/commit/c4ceb5efe16900b5a76996bb40d8e81ef8a7ca16) | Closed unmerged; docs only | `launch_timeout` is documented above with the current default of 20 seconds. |
| [#4](https://github.com/anpicasso/hermes-plugin-chrome-profiles/pull/4) | [aindaco1 @ `fe731e7`](https://github.com/aindaco1/hermes-plugin-chrome-profiles/commit/fe731e719360d72e0284ca3f193bf34063e73f17) | Closed unmerged; stale import target | Removed: the host owns session lifecycle and cleanup under the public provider contract; the plugin only terminates the browsers it launched, on unload. |

## Self-check

```
HERMES_HOME="$(mktemp -d)" PYTHONPATH=~/.hermes/hermes-agent python3 ~/.hermes/plugins/chrome-profiles/__init__.py
HERMES_HOME="$(mktemp -d)" PYTHONPATH=~/.hermes/hermes-agent python3 -m unittest discover -s tests -v
```

The first exercises config resolution against the real helpers and launches
nothing. The second pins the public provider contract (session metadata, no-op
close, per-call active-profile re-read), the mechanics subset (CDP probing, port
checks, holder binding), and — when a Chromium-family binary is installed — a real
headless launch through `create_session`.
