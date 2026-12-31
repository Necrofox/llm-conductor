# Contributing

## Setup

```bash
python -m venv .venv
# Windows: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

Python **≥ 3.11** (development uses 3.13).

## Versions and builds

Git release tags (`vMAJOR.MINOR.PATCH`) are the version source of truth.
setuptools-scm generates `llm_conductor/_version.py` during package builds
and installs; this file is ignored by Git. Do not edit it or bump a version
literal in `__init__.py`.

A clean checkout at `v1.1.1` builds as `1.1.1`. Five commits after that tag
normally build as `1.1.2.dev5+g<commit>`; uncommitted tracked changes add a
date suffix. This guesses the next patch, not the intended next release.
Versions follow reachable tags, not the highest tag elsewhere in the repo.
When releases tag merge commits on `main`, merge `main` back into `dev` after
each release so subsequent dev builds use that release as their baseline.
Build jobs need full Git history and tags (`fetch-depth: 0` in Actions).

Build a local test package or Windows executable with:

```bash
pip install -e ".[dev]"
python -m build
pyinstaller --clean --noconfirm llm-conductor.spec
python llm-conductor.py --version
python tools/smoke_frozen.py dist/llm-conductor.exe --expected-version <version>
```

The PyInstaller spec refreshes the generated version on every build. An
editable install captures the version at installation time: reinstall after
switching commits if you need the source CLI to report the updated version.
Without generated metadata, a checkout can still run and reports
`0.0.0+unknown`. Package/exe builds require SCM metadata (or the metadata in
an sdist) and fail if it is unavailable; there is no guessed release fallback.
The installed package and exe do not need Git or setuptools-scm at runtime.

Dev versions with a `+g<commit>` local segment are for local testing or CI
artifacts. Publish releases to PyPI only from clean release tags.

Text files use LF through `.gitattributes`; Python files also use Git's
built-in Python diff driver. Configure your editor to save text with LF.

## Checks

```bash
ruff check .
mypy llm_conductor
pytest                 # unit + integration + system; no network
pytest -m unit         # or integration | system
```

CI runs on pushes to `main` and pull requests targeting `main`, including
drafts. To run the same checks on a branch, open **Actions → CI → Run
workflow**, select the branch and confirm. The CLI equivalent for `dev` is
`gh workflow run ci.yml --ref dev`.

Live inference (`pytest -m live`) is opt-in — only with a prepared endpoint.
Mutation shield (when touching critical paths): `python tools/mutation_check.py`.
The unmutated copied suite must pass before mutations run; a failing baseline
is a harness error. The copy includes `examples/` for template checks.
`KILLED` means a test detected the changed behavior; `SURVIVED` means it passed.
`HARNESS_ERROR` means pytest could not provide a valid verdict (collection,
setup/teardown, import, timeout, or runner failure). Fix the harness before
interpreting mutation coverage. Harness errors fail the command even for an
equivalent mutant and never count as kills.
Each copied pytest invocation has a 600-second deadline, allowing the offline
packaging baseline to finish on Windows. A deadline still fails as a harness
error; it never counts as a detected mutation.
The harness invalidates the changed module's bytecode before each mutation
and after restoration, so same-size edits cannot reuse a stale mutant.

For a persistence comparison, give the offline benchmark a checkout of the
JSON resume implementation (for example, commit `591f204`):

```bash
python tools/benchmark_progress.py --baseline <checkout> --baseline-label 591f204 --output history/progress-benchmark.json
```

The default fixture has 40,000 nested string leaves and a save interval of
10. Each backend runs in a separate process, first fresh and then fully
resumed. The report separates fixture preparation, storage startup, the
walk/exports, and close. It counts actual serialized JSON bytes, SQLite
commits/autocommit writes, and OS write-transfer requests/bytes including
SQLite journals (Windows and Linux). OS transfers include cached IO and do
not measure physical media writes. API, cache, preview and validation costs
are excluded. The report records the baseline label and source digest; do not
publish machine timings as general performance guarantees.

For complete resumed CLI runs including heartbeat, use a checkout preceding
the background writer change (with the same request/progress formats):

```bash
python tools/benchmark_heartbeat.py --baseline <checkout> --baseline-label <commit> --output history/heartbeat-benchmark.json
```

Each isolated worker seeds 10,000 nested leaves with an in-process HTTP stub,
then measures three fully resumed runs with HTTP forbidden and cache disabled.
Both use a 5-second heartbeat timer and checkpoint interval 10; the baseline
also enables its old leaf publication interval of 1. The report checks output
equality and terminal state, and records successful heartbeat write counts,
bytes, elapsed time, fixture/source digests and environment. It measures the
whole resumed CLI, not SQLite alone, and does not promise a fixed speedup.

## Conventions

Summarized from [AGENTS.md](AGENTS.md); full operator docs are in `doc/`.

1. Magic numbers and defaults → `llm_conductor/constants.py`
2. Absolute imports only
3. Depend on narrow `Protocol`s from `interfaces.py`, not concrete `Config`
4. File IO via `safe_read_file` / `safe_write_file` / `FileOperations`
5. English Google-style docstrings; no backlog task numbers in package code
6. Shared mutable state under locks (keep them even while the pipeline is
   single-threaded)
7. LLM calls only from `_process_leaf`
8. `sys.exit` only in `cli/main.py`
9. Do not import `llm_conductor.config` from `core` / `l10n` / most of `cli`
10. Schema changes go through `llm_conductor/schema.py` (and `init` templates).
    `context.toml` uses the same schema: `TableArray` for `[[rules]]` / `[[leaves]]` and
    `TableMap` for `[templates.<name>]`, not a flat `Setting` list. `init_rows`
    are render-only; loading a catalog does not refill deleted rules

Do not commit secrets (`conductor.toml`, `llm.toml` with literal keys, caches,
logs). Example profiles use `*.example.toml` / `key_env`.

## Pull requests

- Keep changes focused; update `doc/` when behaviour users see changes
- Add or adjust tests with the change
- Ensure ruff / mypy / pytest are clean

Active work after the first public push is tracked in **GitHub Issues**.
Each issue gets exactly one kind label (`bug` / `enhancement` / `feature` /
`concept` / `chore`) — see AGENTS.md and
`.cursor/rules/github-issue-labels.mdc`. Local maintainer journals live under
gitignored `history/` (see AGENTS.md).


## Protected migration checks

Run the offline coordinator tests on Windows and Linux with local files.
They cover physical snapshots, failed writes, stops, recovery and repeat
publication. No service credentials or model endpoint are needed.

```bash
python -m pytest -q tests/integration/test_secure_migration.py tests/integration/test_secure_migration_recovery.py tests/system/test_native_recovery_process.py
python -m tools.smoke_native_recovery
python -m tools.smoke_native_migration
python -m pytest -q tests/unit/test_migration_selection.py tests/integration/test_migration_acceptance.py tests/system/test_configuration_migration_process.py
python tools/mutation_check.py secure_guard_owner secure_external_acl secure_late_digest secure_prepared_guard secure_durability secure_commit secure_fallback secure_recovery_selection secure_recovery_create secure_recovery_access secure_recovery_early upgrade_guard_ignored upgrade_recovery_overwrites_edit
```

For a Windows packaging check, run the ordinary executable smoke test
above. Then build the two internal probes from the repository root.

```powershell
pyinstaller --clean --noconfirm --onefile --paths . --specpath build tools/smoke_native_recovery.py
.\dist\smoke_native_recovery.exe
pyinstaller --clean --noconfirm --onefile --paths . --specpath build tools/smoke_native_migration.py
.\dist\smoke_native_migration.exe
```

Keep these results separate. The recovery probe restores an interrupted
operation. The migration probe uses disposable 1.1.4 and 1.1.5 settings
to check both previews, installation, repeat and job refusal. It checks
terminal output and credential handling. Both probes are test tools.
Do not publish them with the release.

### Two-account access check

The **Linux migration ACL (two UIDs)** CI job runs the six steps below on
a disposable Ubuntu runner with Python 3.13. It installs the package and
creates two unprivileged accounts. The operator grants the service account
directory traversal and read access to the shared control through a named
POSIX ACL. The job compares the numeric owner, group and ACL against the
original after each operator step. The service must read the expected
shared bytes and get a permission error for the private catalog when it
exists. Missing ACL support fails the job. The log records both UIDs, the
original ACL and the outcome of each step.

The same job also runs the installed migrator on two disposable projects.
Both grant the service read access to the original model files. With a
private conductor, updating a shared custom profile must fail before any
write. Creating a private composite profile must succeed. With matching
grants on both inputs, an in-place conversion must preserve service access.
The second UID reads the resulting shared files and tests denial on the
private conductor and composite profile.

For a manual check on Linux or Windows, follow the same sequence.
Use two distinct non-administrator accounts on a disposable local volume
supporting ACLs. Both accounts need the checkout and installed dependencies.
Use an empty directory owned by the operator. Let the service account
traverse it and read a single file named `probe-shared.txt` containing the
ASCII bytes `shared-original` without a newline. Make this permission
explicit or inherited. Give the service no other grants on new private files.
On Linux, test with a named user ACL, for example
`setfacl -m u:service:r-- probe-shared.txt` in that directory.
On Windows, include a run with inheritance enabled on the control file.

Run `python -m tools.check_migration_access STEP DIRECTORY` from the
checkout for each row. Use the same absolute directory each time.

| Step | Account | Expected observation |
| --- | --- | --- |
| `interrupt` | Operator | Installation stops after the private and shared files are written. |
| `pending` | Service | Shared control reads correctly and the private catalog denies access. |
| `restore` | Operator | The original control is restored and the new file is removed. |
| `restored` | Service | Original shared contents are readable. |
| `rewrite` | Operator | A new installation and ordinary atomic replacements succeed. |
| `rewritten` | Service | Shared contents remain readable and the private file still denies access. |

For the configuration cases, use two more empty operator-owned directories.
Allow the service to traverse each directory. Run `seed` as the operator in
each one, then grant the service explicit read access to the files listed
below. Keep all other files private. Run each pair of steps against the
same directory and compare the source ACLs before and after conversion.

| Readable files after seeding | Operator step | Service step |
| --- | --- | --- |
| `llm.toml`, `shared.toml` | `convert-mixed` | `read-mixed` |
| `llm.toml`, `shared.toml`, `conductor.toml` | `convert-shared` | `read-shared` |

The mixed case first checks that both preview and installation reject a
shared destination. It then creates a private `profile.toml` from the
default sources. The shared case upgrades `shared.toml` in place.

A missing control, an unexpected read or a missing private file fails the
probe. Preserve the results with the OS, filesystem and access setup.
A single-account run cannot establish the two-account criterion.
Use only synthetic data and discard the disposable directory after checking
the terminal state and guards. See [operator guidance](doc/migration.md).
