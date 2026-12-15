# hermes-plugin-chrome-profiles

Switch Hermes' browser tools to a named Chromium-family browser over CDP, so the agent
inherits that browser's cookies and logged-in sessions.

Adds one tool, `browser_profile`, and one slash command, `/browser-profile`.

## What it affects

Setting a profile publishes the endpoint as this profile's live CDP override — the same
registry `/browser connect` writes — and mirrors it to `BROWSER_CDP_URL` for the CLI's
status display. That override sits at the top of Hermes' backend precedence, so a switch
redirects **every** browser surface at once:

- `browser_exec` (Browser Use CLI backend)
- the built-in `browser_navigate` / `browser_click` / `browser_snapshot` / `browser_vision` tools
- `browser_vault_fill` and friends (the CDP supervisor is attached for you)

It also flushes this profile's live browser sessions, so the next tool call dials the new
endpoint instead of a stale one.

## Requirements

- A Chromium-family browser: Chrome, Chromium, Brave, Brave Origin, or Edge.
  Firefox and Camofox have no CDP surface and are not supported.
- **Hermes compatibility: `>=0.23.1,<2.0.0`.** 0.27.0 moved the host modules this plugin
  reads (live-CDP override, CDP supervisor, profile-scoped session flush) from
  `tools.browser_session_{cdp,lifecycle}` to `browser.session_{cdp,lifecycle}`; this release
  resolves whichever layout the host has and falls back to the old one, so a single build
  serves both — see [issue #6](https://github.com/anpicasso/hermes-plugin-chrome-profiles/issues/6).
  The full move to the public browser-provider contract (no private imports at all) is v3.
- `browser.backend: off` is fine, `browser-use` is fine, a cloud provider is fine — the
  override wins over all of them. Leaving `browser.cdp_url` unset is still recommended: it
  applies whenever no profile is active, and a stale value there looks like a connected
  browser to anything that reads config directly.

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
| `browser` | — | Which Chromium family binary. Default: your system default Chromium. |
| `binary` | — | Absolute path, overriding `browser` detection. |
| `data_dir` | — | User-data-dir. Default: `~/.hermes/browser-profiles/<name>`. |
| `profile_directory` | — | Profile *inside* the data dir (`Default`, `Profile 2`). |
| `headless` | — | Default: headed, except on a display-less Linux host where a headed launch would die. |
| `unthrottled` | — | Default: **true** — launch with `--disable-background-timer-throttling`, `--disable-backgrounding-occluded-windows` and `--disable-renderer-backgrounding`, so automation keeps full speed when the window is minimized or covered and when tabs are backgrounded. Set `false` to opt out (e.g. a battery-sensitive interactive browser). |

### `data_dir` and your everyday browser

Pointing `data_dir` at a browser's own default profile is **refused**. Chromium ≥136
rejects remote debugging on the default user-data-dir, and your running browser holds it
via `SingletonLock` — the launch fails or attaches to nothing.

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
browser_profile(name="work")             # switch (launches on demand)
browser_profile(disconnect=True)         # release the override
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

Then add a `profiles` block to `config.yaml` (see above). Current Hermes loads the plugin
during `install`/`enable` and reloads the running gateway; if the installer reports
`restart_required`, restart it (`hermes gateway restart`).

## Notes

- Browsers this plugin launched are terminated on plugin unload / reload. A browser that
  was already listening on the port is left alone.
- A port held by a non-CDP process is reported as an error rather than fought over.
- The launched browser is user-visible and may hold live logins; the tool result says so,
  so the agent avoids closing tabs or navigating away from the user's work.
- **Minimized windows keep full speed.** A stock headed Chrome treats a minimized or fully
  covered window as occluded: timers collapse to about one per second, `requestAnimationFrame`
  stops, and `Page.captureScreenshot` slows to seconds or hangs. Launched profiles default to
  `unthrottled: true`, which passes the anti-throttling trio — measured on Chrome 159/Windows
  with the window confirmed minimized (`IsIconic`): without the flags 3.7 timer-ticks/s and
  0.7 raf/s with a ~5 s screenshot; with them 10 ticks/s, 60 raf/s and a sub-second screenshot.
  The flags only take effect at launch: a browser started without them has to be relaunched,
  and `captureBeyondViewport: true` is the partial screenshot fallback that still works on an
  occluded stock window.

## Credits and fork history

This plugin was rebuilt on Hermes 0.23.1's public browser seams. No code from the
v1-era forks below was merged as-is; each capability they proposed exists in the
current implementation through a different seam. The PRs are kept here for the
record, with the exact fork commits.

| PR | Fork | Outcome | Equivalent in v2.0.1 |
|---|---|---|---|
| [#2](https://github.com/anpicasso/hermes-plugin-chrome-profiles/pull/2) | [LaansDole @ `07427b6`](https://github.com/LaansDole/hermes-plugin-chrome-profiles/commit/07427b6e2fd2063553b4d03046dee73b2ddc747e) | Closed unmerged; v1-only patch | Brave/Brave Origin and macOS `.app` discovery come from the host's `hermes_cli.browser_connect.chromium_executable()`; `_launch()` creates `data_dir` before opening its log and appends `--profile-directory`. |
| [#3](https://github.com/anpicasso/hermes-plugin-chrome-profiles/pull/3) | [webbrain-one @ `c4ceb5e`](https://github.com/webbrain-one/hermes-plugin-chrome-profiles/commit/c4ceb5efe16900b5a76996bb40d8e81ef8a7ca16) | Closed unmerged; docs only | `launch_timeout` is documented above with the current default of 20 seconds. |
| [#4](https://github.com/anpicasso/hermes-plugin-chrome-profiles/pull/4) | [aindaco1 @ `fe731e7`](https://github.com/aindaco1/hermes-plugin-chrome-profiles/commit/fe731e719360d72e0284ca3f193bf34063e73f17) | Closed unmerged; stale import target | `_flush_sessions()` uses `tools.browser_session_lifecycle.cleanup_profile_browsers(hermes_home_key())`, the profile-scoped API that replaced `cleanup_all_browsers`. |

The single-instance-lock failure mode (a second launch against a held `data_dir`
being silently absorbed) was diagnosed by
[LaansDole](https://github.com/LaansDole/hermes-plugin-chrome-profiles). The fork
also proposed falling back to the browser's real default user-data-dir when only
`profile_directory` is set; that is deliberately **not** restored: Chromium ≥136
refuses remote debugging on the default directory and the running browser holds
`SingletonLock`, so `_default_dir_clash()` rejects it and points at
`browser.use_real_profile: true` instead.

## Self-check

```
PYTHONPATH=~/.hermes/hermes-agent python3 ~/.hermes/plugins/chrome-profiles/__init__.py
PYTHONPATH=~/.hermes/hermes-agent python3 -m unittest discover -s tests -v
```

The first exercises config resolution against the real host helpers and launches
nothing. The second pins the host seams the switch relies on (session flush, CDP
supervisor, live override) so a renamed helper fails a test instead of leaving a
silent no-op behind.
