# `vers-ci-action`

Reusable GitHub Action for 1-file-per-isolated-KVM-VM CI test fan-out powered by **Burst / `vers-vmm`** warm-RAM snapshots. Zero third-party Python dependencies (Python 3.11+ stdlib only).

## Quick Start

### 1. Add `vers-ci.toml` to your repo root

Minimal 2-line config (auto-infers test discovery globs and common lockfile `cache_globs`):

```toml
setup = "python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt"
test  = ".venv/bin/pytest -q {file}"
```

Or explicit multi-tenant config (see [`examples/vers-ci-python.toml`](./examples/vers-ci-python.toml)):

```toml
project = "my-service"
template = "python"

[base]
cache_globs = ["pyproject.toml", "requirements*.txt", "uv.lock"]
setup_cmd = "python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt"

[pr]
prep_cmd = ".venv/bin/python scripts/generate_schema.py"
prep_watch_globs = ["schema/**/*"]

[test]
pattern = "tests/**/test_*.py"
command = ".venv/bin/pytest -v {file}"
concurrency = 16
junit_format = "pytest"

[snapshots]
keep_base = 3
cleanup_pr = true
```

### 2. Add `.github/workflows/vers-ci.yml`

```yaml
name: Tests (vers-ci)
on:
  push: { branches: [main] }
  pull_request: { branches: [main] }
permissions: { contents: read, checks: write }

jobs:
  build-base:
    if: github.event_name == 'push' && github.ref == 'refs/heads/main'
    runs-on: ubuntu-latest
    concurrency: vers-ci-build-base
    steps:
      - uses: actions/checkout@v4
      - uses: hdresearch/vers-ci-action@v1
        with:
          mode: build-base
          vmm-url: ${{ vars.VERS_VMM_URL }}
          api-key: ${{ secrets.VERS_API_KEY }}

  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: hdresearch/vers-ci-action@v1
        with:
          mode: run
          vmm-url: ${{ vars.VERS_VMM_URL }}
          api-key: ${{ secrets.VERS_API_KEY }}
```

## How It Works

- **`mode: build-base` (on `main`)**: Boots a clean sandbox from `template`, syncs the checkout, runs `base.setup_cmd` (plus `pr.prep_cmd` if configured — background services like Postgres/Redis stay warm in RAM), snapshots it as `vers-ci-base-<project>-<cache_key>`, and prunes old bases beyond `snapshots.keep_base`.
- **`mode: run` (on PRs)**: Resumes the exact matching base snapshot (or starts cleanly from `template` whenever lockfiles, `setup_cmd`, or `template` changed — never reusing stale state across dropped packages), syncs changed PR files, runs `pr.prep_cmd` only if watched files changed, takes a chained PR snapshot, and fans out every test file 1-file-per-isolated-VM in parallel.
- **Security**: `VERS_API_KEY` is passed via runner environment only and is never sent to guest micro-VMs. `{file}` is substituted without shell injection.

## Action Inputs

| Input | Default | Description |
|---|---|---|
| `mode` | `run` | `run` or `build-base` |
| `vmm-url` | *(required)* | Burst / `vers-vmm` API URL |
| `api-key` | `""` | API key (passed via `VERS_API_KEY` env; never sent to guests) |
| `repo` | `.` | Path to checked-out repository |
| `config` | `""` | Optional path to `vers-ci.toml` (auto-discovered at `<repo>/vers-ci.toml`) |
| `project` | `""` | Project name isolating base snapshots |
| `template` | `""` | Burst template name override |
| `pattern` | `""` | Test glob override (newline-separated for multiple) |
| `concurrency` | `""` | Parallel 1-file-per-VM worker count override |
| `pr-id` | PR number or run ID | Identifier embedded in ephemeral PR snapshot name |
| `junit-xml` | `test-results/vers-ci-junit.xml` | JUnit XML output path |
| `metrics-json` | `test-results/vers-ci-metrics.json` | JSON metrics / snapshot metadata path |
| `publish-junit` | `true` | Publish JUnit check annotations via `dorny/test-reporter@v1` |
| `upload-artifacts` | `true` | Upload JUnit XML & metrics JSON as workflow artifacts |
| `extra-args` | `""` | Optional extra CLI args (parsed via `shlex.split`) |

## Outputs

`snapshot-id`, `junit-xml`, `metrics-json`, `passed`, `failed`.
