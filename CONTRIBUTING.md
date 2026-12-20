# Contributing To RailWatch 12306

Thanks for helping improve RailWatch 12306. The project is an Electron desktop app with an embedded Python Selenium runtime, so contributions should protect user privacy, keep automation user-controlled, and avoid unnecessary coupling between the frontend and the 12306 page automation core.

## Development Setup

Use the Python version in `.python-version` and the Node.js major in `.nvmrc`; CI and release builds read the same two files. Create the virtual environment with that Python (for example `py -3.14 -m venv .venv` on Windows):

```bash
python -m venv .venv
.venv\Scripts\activate
python -m pip install --require-hashes -r requirements.lock
npm install
```

Run the app:

```bash
npm run dev
```

## Toolchain Versions And Dependencies

- `.python-version` is the only place the Python version is written. CI, release builds and `RailWatch_runtime.spec` read it, and the spec refuses to build with any other version. Move it once a year, in November, to the version released the previous October, so installers always ship a Python that still gets binary releases.
- `.nvmrc` holds the Node.js major bundled with the pinned Electron release. Change it and `@types/node` together with an Electron upgrade.
- `requirements.txt` (runtime) and `requirements-build.txt` (packaging tools) list direct dependencies only. Every environment installs `requirements.lock`, which pins all packages with hashes. After editing either file or `.python-version`, regenerate it and commit the result:

  ```bash
  uv pip compile requirements-build.txt --universal --generate-hashes --python-version 3.14 --output-file requirements.lock
  ```

- `npm run build:runtime` freezes the runtime from `build/python-venv`, which it creates from `requirements.lock`. Do not run PyInstaller from a shared Python environment: it bundles whatever that environment can import.

## Project Boundaries

- React renderer code lives under `src/`.
- Electron main, preload and Python runtime client code lives under `electron/`.
- Python runtime command handling lives in `railwatch_runtime.py` and `railwatch_bridge.py`.
- Selenium query and monitor logic stays in `gui_12306_0.py` and supporting Python modules.
- Local preferences belong in `railwatch_preferences.py`; do not add desktop UI framework dependencies to Python runtime modules.

## Rules For Contributions

- Do not commit logs, Chrome profiles, cookies, user configs, station caches, build output, release artifacts or downloaded driver binaries.
- Keep test/acceptance reports, implementation plans and historical version documents and screenshots local. Test code and fixtures remain part of the repository.
- Under `docs/`, commit only the current version's release notes and four README screenshots allowed by `.gitignore`. When preparing a release, update that allowlist, untrack the previous version's files with `git rm --cached`, and refresh the README images. Do not add a documentation section to the README.
- Release notes and new changelog entries describe only added features and bug fixes. Omit frontend layout/style changes, download or installation instructions, validation reports and other commentary.
- New automation behavior must be disabled by default and require explicit user confirmation.
- Do not bypass 12306 login, captcha, order confirmation, payment, website rules or service rate limits.
- Keep UI changes accessible and predictable for long-running monitoring workflows.
- Add focused tests when changing state transitions, config validation, runtime protocol behavior, monitor matching, parsing or safety behavior.
- A test module whose `RailWatchBridge` saves notification settings or clears local data sets `setUpModule = isolate_system_keychain` (from `scripts/keychain_isolation.py`). On macOS a bridge without a secret store would otherwise use your own login keychain; the test suite refuses that and fails instead.

## Verification

Run the relevant checks before opening a pull request:

```bash
python -m unittest discover -s tests -p "test_*.py"
python -m compileall -q -l . railwatch_policies
npm run test
npm run build
```

If packaging changed, also run the build and both smoke tests. `--non-ascii-profile` repeats a smoke with the data, and on Windows a copy of the app, under a Chinese-named folder with a space, the way a per-user install sits under `C:\Users\<account>`:

```bash
npm run package
python -X utf8 tests/runtime_order_smoke.py --non-ascii-profile
python -X utf8 tests/packaged_smoke.py --non-ascii-profile
```

## Monitor IPC Benchmark

Activate the project Python environment and use the Node version in `.nvmrc`. From the repository root,
run `node benchmarks/monitor-ipc.mjs --stats` to measure 20, 100 and 300 synthetic trains. Each size
gets five warmups and 101 timed messages. Latency covers a request over a pipe, Python event encoding,
the return pipe and Node JSON parsing. The byte count excludes the line ending. The benchmark uses
a temporary data directory and runs without Chrome, a live account or the renderer.

For a before/after comparison, install Fast Anything separately and scan before editing. Its CLI
requires Node.js 24.14 or later. Keep Node.js 22 on the maintenance project's PATH for the application
and the IPC workload. Run the CLI with the newer Node executable and the installed package's
`dist/cli.js` entry point. The commands below use `fast-anything` for that invocation.

```bash
# Install once in a separate Node.js 24.14+ environment with npm install -g @el4cteo/fast-anything@3.1.1
fast-anything doctor
fast-anything scan --whole --no-infer --workload monitor-ipc
fast-anything prepare --native --focus railwatch_bridge.py
# Edit railwatch_bridge.py in the returned trial directory. Use the printed attempt ID below.
fast-anything verify --attempt a1
fast-anything diff
fast-anything report
```

The comparison includes process startup. Without `--stats`, the script prints a deterministic digest
of decoded events. It checks any duplicate top-level rows against the snapshot before omitting them
from the digest. Run the full verification suite above for changes to the runtime protocol.

## Sale-time browser benchmarks

Use a local Chrome installation. For these browser commands only, set `SE_CHROMEDRIVER` to the absolute
path of a matching driver outside the checkout. Fast Anything excludes ignored binaries from its working
copies. Both workloads use temporary browser profiles, block HTTP and HTTPS, and read synthetic local pages.

```bash
python -B benchmarks/sale_browser.py snapshot --stats
python -B benchmarks/sale_browser.py prefill --stats
fast-anything scan --whole --no-infer --workload sale-snapshot
fast-anything prepare --native --focus railwatch_row_parser.py
```

For the prefill comparison use `sale-prefill` and `railwatch_prefill.py` in the last two commands. Follow
the verification steps above for each trial. The snapshot benchmark checks row handles and hashes all
plain row data. The prefill benchmark starts with an unlocked fixture and simulates the journal marker
and click. Its timing excludes the site's countdown, network and order processing. Run
`python tests/browser_smoke.py`, `python tests/prefill_browser_smoke.py`, `python tests/order_browser_smoke.py`
and `python tests/alternate_seats_browser_smoke.py` for the browser regressions. Restore the original
environment before the full unit suite so driver discovery tests use their temporary drivers.

## Pre-sale fallback replay

Run `python -B benchmarks/sale_fallback.py --stats` to replay a countdown fallback across several
regular intervals and countdown values with a virtual clock. The anonymized trace has three pre-sale
responses. It models a bookable fourth result to check matching. It cannot establish when inventory
actually appeared. The historic fallback only proves the countdown exceeded three seconds. The timed
workload uses four seconds and the virtual replay also tests eight to fifteen seconds.
The original random interval was unrecorded, so the replay approximates it from the third click
acknowledgement and the next click marker. The benchmark runs offline with a fake query executor.

```bash
fast-anything scan --whole --no-infer --workload sale-fallback
fast-anything prepare --native --focus gui_12306_0.py
```

Follow the verification steps above. Without `--stats`, the command waits in real time only from the
third result to the fourth click. Fast Anything also measures interpreter startup and setup. For new
local recordings, `python -B scripts/query_settle_report.py` shows the sampled interval, selected
interval and remaining planned wait when pre-sale evidence persists after the short retries.

## Release Checks

Pushing a version tag runs the Windows and macOS CI jobs inside **Package Release** alongside the installer builds. Check that workflow for the tag's test results. A manual single-platform release also runs both CI jobs.

GitHub Release publication requires successful CI and all selected builds for the same commit. Immediately before creating a release or uploading assets, the workflow checks that the remote tag still points to that commit.

## Pull Request Checklist

- Tests and build commands pass locally.
- README and current release notes reflect relevant user-facing changes and follow the documentation rules above.
- No personal data, cookies, Chrome profiles, local configs or generated artifacts are included.
- Dangerous actions remain opt-in and confirmation-gated.
- The change is scoped to the relevant layer and does not mix unrelated refactors.
