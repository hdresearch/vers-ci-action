# Integrating `hdresearch/vers-ci-action`

This guide is for AI coding agents integrating `hdresearch/vers-ci-action` into a repository. Follow it to generate a sound `vers-ci.toml` and GitHub Actions workflow without hitting common caching, sizing, or security pitfalls.

## How it works

`vers-ci-action` runs every matching test file in its own microVM using [Vers](https://vers.sh) (`vers-vmm` / Burst) warm-RAM snapshots. It operates in two modes:

1. **`build-base` (runs on `main`)**: Boots a clean sandbox from `template`, injects a self-bootstrapping in-guest HTTP daemon (`guest_daemon.py`), syncs the repository into `/workspace/repo`, runs `base.setup_cmd` (and `pr.prep_cmd` when paired with `prep_watch_globs`), saves a snapshot named `vers-ci-base-<project>-<cache_key>`, and prunes older bases beyond `snapshots.keep_base`.
2. **`run` (runs on PRs and pushes)**: Looks up the exact matching base snapshot for the checkout's cache key. If found, it resumes warm RAM; if not, it boots cleanly from `template` (never reusing a mismatched base). It syncs changed files, runs `base.setup_cmd` / `pr.prep_cmd` when needed, takes a chained PR snapshot, fans out each matching test file in its own isolated VM clone, writes JUnit XML and metrics JSON, and deletes the ephemeral PR snapshot.

## Prerequisites

- **GitHub runner**: Linux runner with Python 3.11+ (the action uses the Python standard library only; no `pip install` on the runner).
- **Guest template**: Any Burst / `vers-vmm` template with `python3` installed (used to launch `guest_daemon.py` on `sandbox.guest_port`, default `8080`).
- **Repository configuration**:
  - Repository variable `VERS_VMM_URL` (e.g., `https://burst.vers.sh`)
  - Repository secret `VERS_API_KEY` (kept on the runner; never passed to guests)

## Step 1: Inspect the target repository

Before writing config, inspect the target repository for:

- **Runtime and lockfiles**: Python (`pyproject.toml`, `uv.lock`, `requirements*.txt`, `poetry.lock`), JS/TS (`package.json`, `bun.lock`, `pnpm-lock.yaml`, `package-lock.json`, `yarn.lock`), Rust (`Cargo.lock`), Go (`go.sum`), or Ruby (`Gemfile.lock`).
- **Dependency footprint on disk**: Check whether installed dependencies fit comfortably inside the sandbox overlay (<= ~1–2 GiB) or require a pre-baked template image.
- **Test runner and file layout**: Identify the exact command that runs a single test file (e.g. `.venv/bin/pytest -v {file}`, `bun test {file}`, `npx vitest run {file}`) and the globs that select the intended suite.
- **Background services and codegen**: Check if tests need Postgres, Redis, schema generation, or database migrations that can be warmed once in `setup_cmd` or `prep_cmd`.
- **Workflow conventions**: Check existing `.github/workflows/*.yml` files for action SHA-pinning policies, `actionlint`, branch names (`main` vs `master`), and permission restrictions.

## Step 2: Write `vers-ci.toml`

Place `vers-ci.toml` at the repository root (auto-discovered when the `config` action input is omitted).

### Option A: Two-line shorthand (small/standard repos)

Use the shorthand when the default template, inferred lockfiles, inferred test globs, and default concurrency (`8`) are sufficient:

```toml
setup = "python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt"
test  = ".venv/bin/pytest -q {file}"
```

In this mode:
- `base.cache_globs` defaults to common lockfiles (`pyproject.toml`, `requirements*.txt`, `uv.lock`, `poetry.lock`, `package.json`, `bun.lock`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `Cargo.lock`, `go.sum`, `Gemfile.lock`).
- `test.pattern` is inferred from `test`:
  - `pytest`, `unittest`, or `python` → `**/test_*.py`, `**/*_test.py`
  - `bun test`, `vitest`, or `jest` → `**/*.test.{ts,tsx,js,jsx,mts,mjs,cts,cjs}`, `**/*.spec.{ts,tsx,js,jsx,mts,mjs,cts,cjs}`, `**/*_test.{ts,tsx,js,jsx}`, `**/*_spec.{ts,tsx,js,jsx}`
  - Any other runner requires an explicit `[test].pattern`.
- File discovery matches against `git ls-files --cached --others --exclude-standard`, so gitignored directories (`.venv/`, `node_modules/`, `dist/`) are excluded automatically.

### Option B: Explicit sections (production or custom repos)

Expand into sections when you need a specific `template`, explicit `project` isolation, `prep_cmd`, custom `pattern`s, environment variables, higher `concurrency`, or overlay limits:

```toml
project = "my-service"
template = "python"

[base]
cache_globs = ["pyproject.toml", "uv.lock", "migrations/**/*"]
setup_cmd = "uv sync --frozen"

[base.env]
UV_LINK_MODE = "copy"

[pr]
prep_cmd = ".venv/bin/python scripts/generate_schema.py"
prep_watch_globs = ["schema/**/*", "migrations/**/*"]

[pr.env]
APP_ENV = "test"
PYTHONDONTWRITEBYTECODE = "1"

[test]
pattern = ["tests/**/test_*.py"]
command = ".venv/bin/pytest -v {file}"
concurrency = 16
timeout_secs = 120
junit_format = "pytest" # auto | bun | pytest | generic
suite_name = "my-service-tests"

[sandbox]
overlay_mb = 512
max_dirty_disk_mib = 512
guest_port = 8080
prepare_timeout_secs = 900

[snapshots]
keep_base = 3
cleanup_pr = true
```

### Schema rules and constraints

- **Do not mix shorthand and `[base].setup_cmd`**: Setting both top-level `setup` and `[base].setup_cmd` raises `ConfigError`.
- **Do not set `[sandbox].ram_mib`**: `vers-vmm` ignores `ram_mib` on `POST /v1/sandboxes`, so `config.py` rejects `sandbox.ram_mib` with `ConfigError`. Guest RAM is configured on the host (`--ram-mib`).
- **Do not put `VERS_API_KEY` in `[base.env]` or `[pr.env]`**: Rejected with `ConfigError` so API credentials never enter guest VMs.
- **`project` characters**: Must match `[A-Za-z0-9_.-]+`. Isolates base snapshots when multiple repositories share one tenant.
- **`test.pattern` glob rules**: Accepts a string or list of strings. Supports `**`, `*`, `?`, leading/intermediate `./`, and bracket classes (`[0-9]`, `[!a-z]`). In multi-pattern configs, any pattern matching 0 files prints a warning on stderr.
- **`test.command` and `{file}` substitution**: Accepts a string or argv list. When no shell metacharacters (`&&`, `||`, `;`, `|`, `>`, `<`, `` ` ``, `$()`, newlines, or leading `VAR=`) appear, the command runs as direct `argv` with `{file}` replaced safely. When shell syntax is present, the daemon runs `bash -c` (or `sh -c`) and passes the path via `$VERS_CI_TEST_FILE`. If `{file}` is omitted, the test file path is appended as the final argument.
- **`junit_format`**: Use `"bun"`, `"pytest"`, `"generic"`, or `"auto"` (default). `"auto"` detects Bun and pytest output and falls back to `"generic"`.

## Step 3: Write `.github/workflows/vers-ci.yml`

Use this pattern so `main` builds finish before running tests, PRs do not block on `build-base`, and the workflow skips cleanly until `VERS_VMM_URL` is configured:

```yaml
name: Tests (vers-ci)

on:
  push:
    branches: [main]
  pull_request:
    branches: [main]
  workflow_dispatch:

permissions:
  contents: read
  checks: write

jobs:
  build-base:
    name: Build warm base snapshot
    if: >-
      (github.event_name == 'push' && github.ref == 'refs/heads/main'
      || github.event_name == 'workflow_dispatch')
      && vars.VERS_VMM_URL != ''
    runs-on: ubuntu-latest
    concurrency: vers-ci-build-base
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@v4
      - uses: hdresearch/vers-ci-action@v1
        with:
          mode: build-base
          vmm-url: ${{ vars.VERS_VMM_URL }}
          api-key: ${{ secrets.VERS_API_KEY }}

  test:
    name: Run tests (1-file-per-VM)
    needs: [build-base]
    if: >-
      always()
      && (needs.build-base.result == 'success' || needs.build-base.result == 'skipped')
      && vars.VERS_VMM_URL != ''
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
      - uses: hdresearch/vers-ci-action@v1
        with:
          mode: run
          vmm-url: ${{ vars.VERS_VMM_URL }}
          api-key: ${{ secrets.VERS_API_KEY }}
```

Workflow notes:
- **Never run `build-base` on `pull_request`**: Only trusted branches (`main`, `workflow_dispatch`) should publish base snapshots.
- **Pin SHAs if the target repo requires it**: Replace `@v4` and `@v1` with full commit SHAs (with `# v4` / `# v1.0.5` comments) when the repo enforces pinned actions.
- **`checks: write` permission**: Needed for `dorny/test-reporter@v1` JUnit annotations. If the target repo restricts `checks: write` (or runs on fork PRs without write tokens), set `publish-junit: "false"` and keep `upload-artifacts: "true"`.
- **Multiple test suites in one repo**: Pass distinct `config` paths (or `project`, `pattern`, and `junit-xml` overrides) across separate jobs so each suite gets its own base snapshot namespace and artifact name.

## Step 4: Handle services, `prep_cmd`, and large dependencies

### Warm background services (Postgres, Redis, etc.)

Because snapshots preserve warm RAM and `/tmp`, you can start local services inside `base.setup_cmd` (for example, initializing Postgres in `/tmp/pgdata` and applying migrations). Every test-file VM cloned from the PR snapshot inherits a live, already-migrated database in complete isolation.

- `guest_daemon.py` captures `setup_cmd` and `prep_cmd` stdout/stderr to temporary files rather than pipes, so background daemons that inherit file descriptors do not hang command exit.
- Inside a 1-file-per-VM microVM, per-test database cloning (`CREATE DATABASE ... TEMPLATE`) is often unnecessary when each test file already owns an isolated database instance; evaluate whether test helpers can connect directly to the pre-migrated database.

### `pr.prep_cmd` caching and env inheritance

Understand the two modes of `pr.prep_cmd`:

- **With `prep_watch_globs` set**: `build-base` runs `prep_cmd` and hashes `prep_cmd`, `pr.env`, and all matched `prep_watch_globs` files into the base cache key. On PRs that do not touch watched files, `prep_cmd` is skipped. On PRs that edit or delete watched files, the base cache key misses and `run` starts from a clean template sandbox so stale generated artifacts from `main` cannot mask failures.
- **Without `prep_watch_globs`**: `build-base` leaves `prep_cmd` unrun, and every PR runs `prep_cmd` once on clean pre-prep state before taking the PR snapshot.

**Gotcha — `[pr.env]` is inherited by both `prep_cmd` and test workers**: If `[pr.env]` sets a flag that tells a test worker to skip codegen or setup (e.g., `SKIP_CODEGEN = "1"`), `prep_cmd` also sees that flag. Explicitly `unset` it at the top of `prep_cmd` so generation actually runs.

### Overlay size, `/tmp`, and pre-baked templates

- **`sandbox.overlay_mb` sizes both root overlay and `/tmp`**: `vers-vmm` clamps `overlay_mb` to `16..=4096` MiB (further capped by the host's `--overlay-mb`, default `256`) and mounts `/tmp` tmpfs at `max(overlay_mb, 256)` MiB. Guest RAM does not control `/tmp` size.
- **Large dependency trees (> ~1–2 GiB)**: Do not install gigabytes of `node_modules` or `.venv` into the runtime overlay on every cache miss. Instead, pre-bake locked dependencies into a custom template image:
  1. Install dependencies in the template at `/workspace/repo` (or a system path) and remove tracked source files from `/workspace/repo` before finalizing the image so `vers-ci-action` syncs cleanly without leftover files.
  2. In `base.setup_cmd`, use fast offline paths when pre-baked dependencies are already present, and keep `overlay_mb` sized for `/tmp` (e.g., database data dir + test scratch space).
  3. **Removed-dependency trade-off**: A pre-baked template keeps packages installed at image-build time even if a PR removes one from a lockfile. If strict pruning is required, bake a lockfile hash into the template and fail closed in `setup_cmd` (prompting an image rebuild) when lockfiles diverge, or document the gap.
- **Host capacity ceilings for heavy suites**: If a template uses larger RAM, overlays, or concurrency, ensure the `vers-vmm` host is configured with adequate `--ram-mib`, `--overlay-mb`, `--max-session-ram-mib`, `--max-tenant-snapshot-ram-mib`, and `vers-router` API key `--max-in-flight` >= `2 * concurrency`.

## Step 5: Verify the integration

Before handing off or opening a PR:

1. **Validate TOML syntax and config rules**:
   - Parse `vers-ci.toml` with Python 3.11+ `tomllib` (or run `python3 scripts/vers-ci/vers_ci.py cache-key --repo <target> --json` if this repo is checked out locally).
   - Confirm `vers-ci.toml` has no unknown keys, no `sandbox.ram_mib`, no `VERS_API_KEY` in `env`, and no mix of `setup` and `[base].setup_cmd`.
2. **Verify test file discovery**:
   - Check that `[test].pattern` (or inferred globs) matches the exact expected tracked/unignored test files and produces zero unmatched-pattern warnings.
3. **Verify workflow YAML**:
   - Run `actionlint` if installed in the target repository.
   - Check that `build-base` is gated to `main` / `workflow_dispatch`, `test` declares `needs: [build-base]`, and `vars.VERS_VMM_URL != ''` guards jobs when credentials are not yet provisioned.
4. **Live smoke test (when `VERS_VMM_URL` and `VERS_API_KEY` are available)**:
   - Run `build-base`, then run `run` and inspect the summary, per-file test counts, and JUnit XML.
   - **Check for fake passes**: `vers-ci` warns on stderr and emits 0 passing JUnit testcases if a passing file ran 0 tests, and fails any file with `tests_failed > 0` even if a wrapper exited `0`. Confirm `tests_passed` matches the real suite count.
   - Run one negative control (temporarily break an assertion in a test file) and confirm `run` exits `1` and records the failure in JUnit XML, then revert the change.

## Quick reference: cache-key invalidation

A base snapshot (`vers-ci-base-<project>-<cache_key>`) is reused **only** on an exact `cache_key` match. Any change to the following forces a clean sandbox boot from `template`:

- `guest_daemon.py` or `repo_tree.py` (action updates roll bases automatically)
- `template`
- `base.setup_cmd`, `base.env`, or any file matching `base.cache_globs`
- `pr.prep_cmd`, `pr.env`, or any file matching `pr.prep_watch_globs` (when both `prep_cmd` and `prep_watch_globs` are set)
- `--salt` (if passed via `extra-args`)
