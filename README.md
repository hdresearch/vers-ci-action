# Vers CI

<p>
  <a href="https://github.com/hdresearch/vers-ci-action/tags"><img src="https://img.shields.io/github/v/tag/hdresearch/vers-ci-action?label=version" alt="Latest Tag"></a>
  <a href="https://github.com/hdresearch/vers-ci-action/actions/workflows/ci.yml"><img src="https://github.com/hdresearch/vers-ci-action/actions/workflows/ci.yml/badge.svg" alt="CI Status"></a>
</p>

Run every test file in its own microVM on GitHub Actions, backed by [Vers](https://vers.sh) warm-RAM snapshots.

```yaml
- uses: hdresearch/vers-ci-action@v1
  with:
    vmm-url: ${{ vars.VERS_VMM_URL }}
    api-key: ${{ secrets.VERS_API_KEY }}
```

## Getting Started

1. Add a `vers-ci.toml` at the root of your repository:

```toml
setup = "python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt"
test  = ".venv/bin/pytest -q {file}"
```

For this two-line form, Vers CI infers common lockfiles (`pyproject.toml`, `requirements*.txt`, `uv.lock`, `package.json`, `bun.lock`, `Cargo.lock`, etc.) and default test globs for pytest, unittest, Bun, Vitest, and Jest.

2. Add `.github/workflows/vers-ci.yml`:

```yaml
name: Tests

on:
  push:
    branches: [main]
  pull_request:
    branches: [main]

permissions:
  contents: read
  checks: write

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

3. Set `VERS_VMM_URL` as a repository variable and `VERS_API_KEY` as a repository secret.

That's it. On pushes to `main`, `build-base` boots a clean sandbox, runs `setup` (leaving installed dependencies and any background services warm in memory), and saves a base snapshot. On pull requests, `run` resumes that snapshot, syncs changed files, takes a PR snapshot, and runs each matching test file in its own isolated microVM in parallel.

> [!NOTE]
> Whenever a PR changes a lockfile, a `prep_watch_globs` input, `setup_cmd`, `prep_cmd`, `template`, or the action's guest daemon version, `run` starts from a clean sandbox instead of reusing the previous base snapshot, so removed packages or schemas cannot hide behind stale state. `VERS_API_KEY` stays on the GitHub Actions runner and is never passed into guest VMs, and `{file}` is substituted without shell evaluation.

## Configuration

When you need custom templates, self-serve OCI images, PR prep commands, concurrency limits, or snapshot retention, expand `vers-ci.toml` into explicit sections. Set `image = "ghcr.io/org/ci:tag"` (or a `[template]` table) to have Burst ingest your container image on demand via `/v1/templates`, and run `vers_ci.py inspect` / `vers_ci.py check` (or `mode: check`) to inspect endpoint ceilings and validate your config. If you set `[pr].prep_cmd`, it runs during `build-base` and only re-runs on PRs that touch `prep_watch_globs`.

<details>
<summary>Full <code>vers-ci.toml</code> example</summary>

```toml
project = "my-service"
template = "python"

[base]
cache_globs = ["pyproject.toml", "requirements*.txt", "uv.lock"]
setup_cmd = "python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt"

[pr]
prep_cmd = ".venv/bin/python scripts/generate_schema.py"
prep_watch_globs = ["schema/**/*"]

[pr.env]
APP_ENV = "test"

[test]
pattern = "tests/**/test_*.py"
command = ".venv/bin/pytest -v {file}"
concurrency = 16
timeout_secs = 120
junit_format = "pytest"

[sandbox]
# overlay_mb = 256
# max_dirty_disk_mib = 256

[snapshots]
keep_base = 3
cleanup_pr = true
```

</details>

See [`examples/vers-ci-python.toml`](./examples/vers-ci-python.toml) for a commented reference. The runner uses Python 3.11+ stdlib only, with no extra dependencies to install on the runner.

## Inputs

| Name | Description | Default |
| --- | --- | --- |
| `vmm-url` | Burst or `vers-vmm` API URL (optional only for offline `check` mode) | `""` |
| `api-key` | API key for the VMM endpoint (kept on the runner) | `""` |
| `registry-username` | Optional OCI registry username for private template ingestion (runner-only) | `""` |
| `registry-password` | Optional OCI registry password/token for private template ingestion (runner-only) | `""` |
| `mode` | `run`, `build-base`, `check`, or `inspect` | `"run"` |
| `repo` | Path to the checked-out repository | `"."` |
| `config` | Path to `vers-ci.toml` (auto-discovered at `<repo>/vers-ci.toml`) | `""` |
| `project` | Project name isolating base snapshots within a tenant | `""` |
| `template` | Burst template name override | `""` |
| `pattern` | Test glob override (newline-separated for multiple) | `""` |
| `concurrency` | Parallel VM worker count override | `""` |
| `pr-id` | Identifier embedded in the ephemeral PR snapshot name | PR number or run ID |
| `junit-xml` | Output path for JUnit XML results | `"test-results/vers-ci-junit.xml"` |
| `metrics-json` | Output path for JSON metrics and snapshot metadata | `"test-results/vers-ci-metrics.json"` |
| `publish-junit` | Publish JUnit check annotations via `dorny/test-reporter@v1` | `"true"` |
| `upload-artifacts` | Upload JUnit XML and metrics JSON as workflow artifacts | `"true"` |
| `extra-args` | Extra CLI arguments for `vers_ci.py` (parsed with `shlex.split`) | `""` |

## Outputs

| Name | Description |
| --- | --- |
| `snapshot-id` | Base snapshot ID (`build-base`) or PR snapshot ID (`run`) |
| `junit-xml` | Path to the generated JUnit XML report, if created |
| `metrics-json` | Path to the generated metrics JSON file, if created |
| `passed` | Number of passing test files (`run`) |
| `failed` | Number of failing or errored test files (`run`) |

## Examples

- GitHub Actions workflow ([`examples/vers-ci.yml`](./examples/vers-ci.yml))
- Python / pytest configuration ([`examples/vers-ci-python.toml`](./examples/vers-ci-python.toml))
- Agent integration guide ([`AGENTS.md`](./AGENTS.md))

## License

[MIT](./LICENSE)

---

Part of [Vers](https://vers.sh).
