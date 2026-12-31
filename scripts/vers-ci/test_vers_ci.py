#!/usr/bin/env python3
"""Unit tests for vers-ci-action (generic runner, config, guest daemon, JUnit XML, action.yml)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest import mock

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import config as vers_ci_config
import vers_ci
from guest_daemon import (
    GuestDaemonState,
    build_test_command,
    make_handler,
    parse_bun_test_output,
    parse_cargo_test_output,
    parse_generic_output,
    parse_pytest_output,
    parse_test_output,
)
from junit import format_markdown_summary, summarize_latencies, write_junit_xml
from repo_tree import apply_changes, checkout_tree, read_tree, select, write_bundle
from vmm_client import VmmClient, VmmError


def write(root: pathlib.Path, rel: str, content: str | bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


def git(repo: pathlib.Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class FakeVmm:
    """In-memory stand-in for vers-vmm / Burst HTTP API backed by real GuestDaemonState."""

    def __init__(self, tmp: pathlib.Path) -> None:
        self.tmp = tmp
        self.next_id = 0
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.sandboxes: dict[str, tuple[ThreadingHTTPServer, GuestDaemonState, threading.Thread]] = {}
        self.create_calls: list[dict[str, Any]] = []
        self.api_key = "secret-key"

    def create_sandbox(
        self,
        *,
        snapshot: str | None = None,
        template: str | None = None,
        overlay_mb: int | None = None,
        max_dirty_disk_mib: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self.create_calls.append(
            {
                "snapshot": snapshot,
                "template": template,
                "overlay_mb": overlay_mb,
                "max_dirty_disk_mib": max_dirty_disk_mib,
                **kwargs,
            }
        )
        self.next_id += 1
        sbx_id = f"sbx-{self.next_id}"
        sbx_dir = self.tmp / sbx_id
        repo_dir = sbx_dir / "repo"
        if snapshot is not None:
            if snapshot not in self.snapshots:
                raise VmmError("not found", status=404)
            snap = self.snapshots[snapshot]
            shutil.copytree(snap["repo"], repo_dir, symlinks=True)
            guest = GuestDaemonState(repo_root=str(repo_dir), upload_path=str(sbx_dir / "upload.bin"))
            guest.paths = list(snap["guest_state"]["paths"])
            guest.keys = dict(snap["guest_state"]["keys"])
            guest.synced_tree = snap["guest_state"]["synced_tree"]
        else:
            repo_dir.mkdir(parents=True)
            guest = GuestDaemonState(repo_root=str(repo_dir), upload_path=str(sbx_dir / "upload.bin"))

        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(guest))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.sandboxes[sbx_id] = (server, guest, thread)
        return {
            "id": sbx_id,
            "clone_us": 400,
            "ports": {"8080": f"http://127.0.0.1:{server.server_port}"},
        }

    def sandbox_port_url(self, sbx: dict[str, Any], port: int) -> str:
        return str(sbx["ports"][str(port)])

    def wait_for_guest(self, port_url: str, *, timeout: float = 60.0) -> None:
        VmmClient("http://127.0.0.1:1").wait_for_guest(port_url, timeout=timeout)

    def guest_request_json(
        self, port_url: str, method: str, path: str, body: Any = None, *, timeout: float = 60.0
    ) -> tuple[int, Any]:
        return VmmClient("http://127.0.0.1:1", api_key=self.api_key).guest_request_json(
            port_url, method, path, body, timeout=timeout
        )

    def find_snapshot_by_name(self, name: str) -> dict[str, Any] | None:
        for snap in self.snapshots.values():
            if snap["name"] == name and snap.get("state") != "unavailable":
                return snap
        return None

    def _stop(self, sandbox_id: str) -> GuestDaemonState:
        server, guest, _ = self.sandboxes.pop(sandbox_id)
        server.shutdown()
        server.server_close()
        return guest

    def snapshot_sandbox(self, sandbox_id: str, *, name: str | None = None, **_: Any) -> dict[str, Any]:
        guest = self._stop(sandbox_id)
        snap_id = f"snap-{sandbox_id}"
        for existing in self.snapshots.values():
            existing["age_secs"] = existing.get("age_secs", 0) + 10
        self.snapshots[snap_id] = {
            "id": snap_id,
            "name": name,
            "age_secs": 0,
            "repo": pathlib.Path(guest.repo_root),
            "guest_state": {
                "paths": guest.paths,
                "keys": guest.keys,
                "synced_tree": guest.synced_tree,
            },
        }
        return self.snapshots[snap_id]

    def list_snapshots(self) -> list[dict[str, Any]]:
        return list(self.snapshots.values())

    def delete_snapshot(self, snap_id: str) -> None:
        self.snapshots.pop(snap_id, None)

    def delete_sandbox(self, sandbox_id: str) -> None:
        self._stop(sandbox_id)


class ConfigTests(unittest.TestCase):
    def test_minimal_two_line_shorthand_infers_patterns_and_lockfiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "my_service"
            repo.mkdir()
            write(
                repo,
                "vers-ci.toml",
                'setup = "python3 -m pip install -r requirements.txt"\n'
                'test = "pytest -q {file}"\n',
            )
            cfg = vers_ci_config.load_config(repo)
            self.assertEqual(cfg.project, "my_service")
            self.assertEqual(cfg.base.setup_cmd, "python3 -m pip install -r requirements.txt")
            self.assertEqual(cfg.test.command, "pytest -q {file}")
            self.assertEqual(cfg.test.patterns, ["**/test_*.py", "**/*_test.py"])
            self.assertTrue(cfg.test.patterns_inferred)
            self.assertIn("requirements*.txt", cfg.base.cache_globs)
            self.assertIn("bun.lock", cfg.base.cache_globs)

            write(repo, "vers-ci.toml", 'setup = "bun install"\ntest = "bun test {file}"\n')
            js_cfg = vers_ci_config.load_config(repo)
            self.assertIn("**/*.test.ts", js_cfg.test.patterns)
            self.assertIn("**/*.test.js", js_cfg.test.patterns)
            self.assertIn("**/*.spec.tsx", js_cfg.test.patterns)
            self.assertIn("**/*_test.ts", js_cfg.test.patterns)

            write(repo, "vers-ci.toml", 'setup = "echo a"\n[base]\nsetup_cmd = "echo b"\n')
            with self.assertRaises(vers_ci_config.ConfigError):
                vers_ci_config.load_config(repo)

    def test_example_python_toml_and_cli_overrides(self) -> None:
        ex = SCRIPT_DIR.parent.parent / "examples" / "vers-ci-python.toml"
        with tempfile.TemporaryDirectory() as tmp:
            cfg = vers_ci_config.load_config(pathlib.Path(tmp), ex)
            self.assertEqual(cfg.project, "my-python-service")
            self.assertEqual(cfg.template, "python")
            self.assertEqual(cfg.test.concurrency, 16)
            self.assertEqual(cfg.snapshots.keep_base, 3)

            args = vers_ci.build_parser().parse_args(
                ["run", "--repo", tmp, "--config", str(ex), "--template", "node", "--concurrency", "4"]
            )
            eff = vers_ci_config.apply_cli_overrides(cfg, args)
            self.assertEqual(eff.template, "node")
            self.assertEqual(eff.test.concurrency, 4)

    def test_forbids_vers_api_key_in_guest_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            write(repo, "vers-ci.toml", '[pr.env]\nVERS_API_KEY = "nope"\n')
            with self.assertRaises(vers_ci_config.ConfigError):
                vers_ci_config.load_config(repo)

    def test_rejects_unsupported_sandbox_ram_mib(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            write(repo, "vers-ci.toml", "[sandbox]\nram_mib = 2048\n")
            with self.assertRaises(vers_ci_config.ConfigError) as ctx:
                vers_ci_config.load_config(repo)
            self.assertIn("--ram-mib", str(ctx.exception))


class GenericRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.repo = self.tmp / "pyrepo"
        write(self.repo, ".gitignore", ".base_marker\n.prep_marker\n.venv_pkgs/\n__pycache__/\n")
        write(self.repo, "requirements.txt", "v1\n")
        write(self.repo, "schema/model.txt", "s1\n")
        write(
            self.repo,
            "vers-ci.toml",
            """
project = "pydemo"
template = "python"

[base]
cache_globs = ["requirements.txt"]
setup_cmd = "cp requirements.txt .base_marker"

[pr]
prep_cmd = "cp schema/model.txt .prep_marker"
prep_watch_globs = ["schema/**"]

[pr.env]
MY_TEST_ENV = "hello-vers"

[test]
pattern = "tests/**/test_*.py"
command = "python3 {file}"
concurrency = 2

[sandbox]
overlay_mb = 256
max_dirty_disk_mib = 128

[snapshots]
keep_base = 2
cleanup_pr = true
""",
        )
        write(
            self.repo,
            "tests/test_alpha.py",
            "import os, pathlib\n"
            "assert pathlib.Path('.base_marker').read_text().strip() == 'v1'\n"
            "assert os.environ.get('MY_TEST_ENV') == 'hello-vers'\n"
            "assert 'VERS_API_KEY' not in os.environ\n"
            "print('tests/test_alpha.py::test_ok PASSED')\n"
            "print('1 passed in 0.01s')\n",
        )
        write(
            self.repo,
            "tests/test_beta.py",
            "import pathlib\n"
            "assert pathlib.Path('.prep_marker').read_text().strip() == 's1'\n"
            "print('tests/test_beta.py::test_prep_from_base PASSED')\n"
            "print('1 passed in 0.01s')\n",
        )
        git(self.repo, "init")
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "initial")

        self.vmm = FakeVmm(self.tmp / "vmm")

    def cli(self, *argv: str) -> tuple[int, str]:
        args = vers_ci.build_parser().parse_args([argv[0], "--repo", str(self.repo), *argv[1:]])
        out = io.StringIO()
        with (
            mock.patch.object(vers_ci, "VmmClient", return_value=self.vmm),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
        ):
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            return args.func(args), out.getvalue()

    def test_build_base_and_pr_prep_watch_globs(self) -> None:
        code, out = self.cli("build-base")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.vmm.create_calls[0]["template"], "python")
        self.assertEqual(self.vmm.create_calls[0]["overlay_mb"], 256)
        self.assertEqual(self.vmm.create_calls[0]["max_dirty_disk_mib"], 128)
        base_id = next(iter(self.vmm.snapshots))

        # Untouched schema/** -> PR skips prep_cmd AND still has .prep_marker == 's1' from base!
        junit_path = self.tmp / "out" / "junit.xml"
        json_path = self.tmp / "out" / "metrics.json"
        code, out = self.cli("run", "--junit-xml", str(junit_path), "--json-out", str(json_path))
        self.assertEqual(code, 0, out)
        report = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(report["base_snapshot_id"], base_id)
        self.assertEqual(report["pr_snapshot"]["sync"]["steps"], [])
        self.assertEqual(report["summary"]["files_passed"], 2)
        self.assertNotIn(report["pr_snapshot"]["snapshot_id"], self.vmm.snapshots)

        root = ET.fromstring(junit_path.read_text(encoding="utf-8"))
        self.assertEqual(root.attrib["tests"], "2")
        self.assertEqual(root.attrib["failures"], "0")

        # Modifying schema/model.txt changes the base cache key so the PR starts clean
        # (never running prep_cmd on top of stale output from main's base snapshot).
        write(self.repo, "schema/model.txt", "s2\n")
        write(
            self.repo,
            "tests/test_beta.py",
            "import pathlib\n"
            "assert pathlib.Path('.prep_marker').read_text().strip() == 's2'\n"
            "print('tests/test_beta.py::test_prep PASSED')\n",
        )
        code, out = self.cli("run", "--json-out", str(json_path))
        self.assertEqual(code, 0, out)
        report2 = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertIsNone(report2["base_snapshot_id"])
        self.assertEqual(report2["pr_snapshot"]["sync"]["steps"], ["setup", "prep"])

    def test_deleted_prep_input_starts_clean_and_fails(self) -> None:
        (self.repo / "tests" / "test_beta.py").unlink()
        write(self.repo, "schema/a.txt", "a\n")
        write(self.repo, "schema/b.txt", "b\n")
        write(
            self.repo,
            "vers-ci.toml",
            'project = "pydemo"\n'
            'template = "python"\n'
            '[base]\n'
            'cache_globs = ["requirements.txt"]\n'
            'setup_cmd = "true"\n'
            '[pr]\n'
            'prep_watch_globs = ["schema/**/*"]\n'
            'prep_cmd = "mkdir -p .gen && for f in schema/*.txt; do [ -f \\"$f\\" ] && cp \\"$f\\" .gen/; done"\n'
            '[test]\n'
            'pattern = "tests/**/test_*.py"\n'
            'command = "python3 {file}"\n',
        )
        write(
            self.repo,
            "tests/test_alpha.py",
            "import pathlib, sys\n"
            "if not pathlib.Path('.gen/b.txt').exists():\n"
            "    print('FAILED tests/test_alpha.py::test_needs_b - Missing .gen/b.txt')\n"
            "    sys.exit(1)\n"
            "print('tests/test_alpha.py::test_needs_b PASSED')\n",
        )
        code, out = self.cli("build-base")
        self.assertEqual(code, 0, out)
        code, out = self.cli("run")
        self.assertEqual(code, 0, out)

        # Deleting schema/b.txt must start clean (no stale .gen/b.txt) and FAIL.
        (self.repo / "schema" / "b.txt").unlink()
        json_path = self.tmp / "deleted_schema.json"
        code, out = self.cli("run", "--json-out", str(json_path))
        self.assertEqual(code, 1, out)
        report = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertIsNone(report["base_snapshot_id"])
        self.assertEqual(report["pr_snapshot"]["sync"]["steps"], ["setup", "prep"])
        self.assertEqual(report["summary"]["files_failed"], 1)

    def test_prep_without_watch_globs_runs_on_clean_pre_prep_base(self) -> None:
        (self.repo / "tests" / "test_beta.py").unlink()
        write(self.repo, "schema/a.txt", "a\n")
        write(self.repo, "schema/b.txt", "b\n")
        write(
            self.repo,
            "vers-ci.toml",
            'project = "pydemo"\n'
            'template = "python"\n'
            '[base]\n'
            'cache_globs = ["requirements.txt"]\n'
            'setup_cmd = "touch .setup_done"\n'
            '[pr]\n'
            'prep_cmd = "mkdir -p .gen && for f in schema/*.txt; do [ -f \\"$f\\" ] && cp \\"$f\\" .gen/; done"\n'
            '[test]\n'
            'pattern = "tests/**/test_*.py"\n'
            'command = "python3 {file}"\n',
        )
        write(
            self.repo,
            "tests/test_alpha.py",
            "import pathlib, sys\n"
            "assert pathlib.Path('.setup_done').exists()\n"
            "if not pathlib.Path('.gen/b.txt').exists():\n"
            "    print('FAILED tests/test_alpha.py::test_needs_b - Missing .gen/b.txt')\n"
            "    sys.exit(1)\n"
            "print('tests/test_alpha.py::test_needs_b PASSED')\n",
        )
        base_out = self.tmp / "base_noprep.json"
        code, out = self.cli("build-base", "--out", str(base_out))
        self.assertEqual(code, 0, out)
        base_info = json.loads(base_out.read_text(encoding="utf-8"))
        self.assertEqual(base_info["sync"]["steps"], ["setup"])

        # PR resumes the clean pre-prep base and runs prep once.
        (self.repo / "schema" / "b.txt").unlink()
        json_path = self.tmp / "pr_noprep.json"
        code, out = self.cli("run", "--json-out", str(json_path))
        self.assertEqual(code, 1, out)
        report = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(report["base_snapshot_id"], base_info["snapshot_id"])
        self.assertEqual(report["pr_snapshot"]["sync"]["steps"], ["prep"])
        self.assertEqual(report["summary"]["files_failed"], 1)

    def test_two_line_config_discovers_all_pytest_layouts_and_ignores_gitignored(self) -> None:
        # Four test files (1 passing, 3 failing in root, *_test.py, and nested pkg/) plus a
        # gitignored .venv test file: two-line config must run all 4 repo tests, fail, and skip .venv.
        (self.repo / "tests" / "test_alpha.py").unlink()
        (self.repo / "tests" / "test_beta.py").unlink()
        write(self.repo, ".gitignore", ".venv/\n__pycache__/\n")
        write(
            self.repo,
            "vers-ci.toml",
            'setup = "true"\n'
            'test = "python3 {file}"\n',
        )
        write(self.repo, "tests/test_ok.py", "print('tests/test_ok.py::test_ok PASSED')\n")
        write(self.repo, "tests/other_test.py", "import sys\nprint('FAILED tests/other_test.py::test_fail')\nsys.exit(1)\n")
        write(self.repo, "test_root.py", "import sys\nprint('FAILED test_root.py::test_fail')\nsys.exit(1)\n")
        write(self.repo, "pkg/test_sub.py", "import sys\nprint('FAILED pkg/test_sub.py::test_fail')\nsys.exit(1)\n")
        write(self.repo, ".venv/lib/test_ignored.py", "raise SystemExit(1)\n")

        json_path = self.tmp / "two_line_4files.json"
        code, out = self.cli("run", "--json-out", str(json_path))
        self.assertEqual(code, 1, out)
        report = json.loads(json_path.read_text(encoding="utf-8"))
        discovered = sorted(r["file"] for r in report["results"])
        self.assertEqual(
            discovered,
            ["pkg/test_sub.py", "test_root.py", "tests/other_test.py", "tests/test_ok.py"],
        )
        self.assertEqual(report["summary"]["files_passed"], 1)
        self.assertEqual(report["summary"]["files_failed"], 3)

    def test_explicit_patterns_support_leading_dotslash_brackets_and_warn_unmatched(self) -> None:
        (self.repo / "tests" / "test_alpha.py").unlink()
        (self.repo / "tests" / "test_beta.py").unlink()
        write(self.repo, "tests/test_1.py", "print('tests/test_1.py::test_1 PASSED')\n")
        write(self.repo, "tests/test_2.py", "print('tests/test_2.py::test_2 PASSED')\n")
        write(self.repo, "tests/test_a.py", "print('tests/test_a.py::test_a PASSED')\n")
        write(self.repo, "tests/test_b.py", "print('tests/test_b.py::test_b PASSED')\n")
        write(
            self.repo,
            "vers-ci.toml",
            'project = "pydemo"\n'
            'template = "python"\n'
            '[base]\n'
            'cache_globs = ["requirements.txt"]\n'
            'setup_cmd = "true"\n'
            '[test]\n'
            'pattern = ["./tests/test_[0-9].py", "tests/test_[a].py", "tests/test_[!12ab].py"]\n'
            'command = "python3 {file}"\n',
        )
        json_path = self.tmp / "bracket_dotslash.json"
        code, out = self.cli("run", "--json-out", str(json_path))
        self.assertEqual(code, 0, out)
        report = json.loads(json_path.read_text(encoding="utf-8"))
        discovered = sorted(r["file"] for r in report["results"])
        self.assertEqual(discovered, ["tests/test_1.py", "tests/test_2.py", "tests/test_a.py"])
        self.assertIn("matched 0 files", out)

        # Verify repo_tree.select handles negated classes without matching '/', plus unclosed '['.
        tree = {
            "tests/test_a.py": "f:1",
            "tests/test_b.py": "f:2",
            "tests/test_sub/x.py": "f:3",
            "tests/test_[raw.py": "f:4",
        }
        self.assertEqual(sorted(select(tree, ["./tests/test_[!a].py"])), ["tests/test_b.py"])
        self.assertEqual(sorted(select(tree, ["tests/test_[raw.py"])), ["tests/test_[raw.py"])

    def test_swallowed_exit_code_with_parsed_failure_still_fails(self) -> None:
        (self.repo / "tests" / "test_beta.py").unlink()
        write(
            self.repo,
            "vers-ci.toml",
            'project = "pydemo"\n'
            'template = "python"\n'
            '[base]\n'
            'cache_globs = ["requirements.txt"]\n'
            'setup_cmd = "true"\n'
            '[test]\n'
            'pattern = "tests/**/test_*.py"\n'
            'command = "python3 {file}"\n'
            'junit_format = "pytest"\n',
        )
        # Simulates a wrapper script that prints a real failure but exits 0.
        write(
            self.repo,
            "tests/test_alpha.py",
            "print('FAILED tests/test_alpha.py::test_boom - AssertionError: bad')\n"
            "print('1 failed in 0.01s')\n",
        )
        json_path = self.tmp / "swallowed.json"
        code, out = self.cli("run", "--json-out", str(json_path))
        self.assertEqual(code, 1, out)
        report = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(report["summary"]["files_passed"], 0)
        self.assertEqual(report["summary"]["files_failed"], 1)
        self.assertEqual(report["summary"]["tests_failed"], 1)

    def test_daemon_update_rolls_base_cache_key(self) -> None:
        code, out = self.cli("build-base")
        self.assertEqual(code, 0, out)
        orig_digest = vers_ci.daemon_digest
        try:
            vers_ci.daemon_digest = lambda: "deadbeef" * 8
            json_path = self.tmp / "daemon_bump.json"
            code, out = self.cli("run", "--json-out", str(json_path))
            self.assertEqual(code, 0, out)
            report = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertIsNone(report["base_snapshot_id"])
            self.assertEqual(report["pr_snapshot"]["sync"]["steps"], ["setup", "prep"])
        finally:
            vers_ci.daemon_digest = orig_digest

    def test_cold_pr_without_base_runs_setup_and_prep(self) -> None:
        json_path = self.tmp / "cold.json"
        code, out = self.cli("run", "--json-out", str(json_path))
        self.assertEqual(code, 0, out)
        report = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertIsNone(report["base_snapshot_id"])
        self.assertEqual(report["pr_snapshot"]["sync"]["steps"], ["setup", "prep"])

    def test_dropped_package_starts_clean_and_fails(self) -> None:
        (self.repo / "tests" / "test_beta.py").unlink()
        write(self.repo, "requirements.txt", "pkg_a\npkg_b\n")
        write(
            self.repo,
            "vers-ci.toml",
            'project = "pydemo"\n'
            'template = "python"\n'
            'setup = "mkdir -p .venv_pkgs && while read -r p; do [ -n \\"$p\\" ] && touch \\".venv_pkgs/$p\\"; done < requirements.txt"\n'
            'test = "python3 {file}"\n',
        )
        write(
            self.repo,
            "tests/test_alpha.py",
            "import pathlib, sys\n"
            "if not pathlib.Path('.venv_pkgs/pkg_b').exists():\n"
            "    print('FAILED tests/test_alpha.py::test_needs_b - ModuleNotFoundError: pkg_b')\n"
            "    sys.exit(1)\n"
            "print('tests/test_alpha.py::test_needs_b PASSED')\n",
        )
        code, out = self.cli("build-base")
        self.assertEqual(code, 0, out)
        code, out = self.cli("run")
        self.assertEqual(code, 0, out)

        # Dropping pkg_b must start clean and FAIL (not falsely pass on main's old .venv_pkgs).
        write(self.repo, "requirements.txt", "pkg_a\n")
        json_path = self.tmp / "dropped.json"
        code, out = self.cli("run", "--json-out", str(json_path))
        self.assertEqual(code, 1, out)
        report = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertIsNone(report["base_snapshot_id"])
        self.assertEqual(report["summary"]["files_failed"], 1)

    def test_template_switch_does_not_reuse_old_base(self) -> None:
        code, out = self.cli("build-base")
        self.assertEqual(code, 0, out)
        toml_text = (self.repo / "vers-ci.toml").read_text(encoding="utf-8")
        write(self.repo, "vers-ci.toml", toml_text.replace('template = "python"', 'template = "node"'))
        before = len(self.vmm.create_calls)
        json_path = self.tmp / "switch.json"
        code, out = self.cli("run", "--json-out", str(json_path))
        self.assertEqual(code, 0, out)
        report = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertIsNone(report["base_snapshot_id"])
        self.assertEqual(self.vmm.create_calls[before]["template"], "node")
        self.assertIsNone(self.vmm.create_calls[before]["snapshot"])

    def test_keep_base_prunes_older_snapshots_per_project(self) -> None:
        code, out = self.cli("build-base", "--project", "other-proj")
        self.assertEqual(code, 0, out)
        built: list[str] = []
        for idx in range(4):
            write(self.repo, "requirements.txt", f"v{idx}\n")
            out_file = self.tmp / f"b{idx}.json"
            code, out = self.cli("build-base", "--out", str(out_file))
            self.assertEqual(code, 0, out)
            built.append(json.loads(out_file.read_text())["snapshot_id"])
        pydemo_bases = [s["id"] for s in self.vmm.snapshots.values() if s["name"].startswith("vers-ci-base-pydemo-")]
        other_bases = [s["id"] for s in self.vmm.snapshots.values() if s["name"].startswith("vers-ci-base-other-proj-")]
        self.assertEqual(len(other_bases), 1)
        self.assertEqual(set(pydemo_bases), set(built[-2:]))


class SecurityAndParsersTests(unittest.TestCase):
    def test_file_placeholder_prevents_shell_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            pwn = t / "pwned"
            evil = f"tests/test_$(touch {pwn});echo_hi.py"
            write(t, evil, "print('safe')\n")
            argv, env = build_test_command("python3 {file}", evil)
            self.assertEqual(argv, ["python3", evil])
            self.assertEqual(env, {})
            subprocess.run(argv, cwd=t, check=True, capture_output=True)
            self.assertFalse(pwn.exists())

            argv2, env2 = build_test_command("FOO=1 python3 {file} | cat", evil)
            self.assertEqual(env2, {"VERS_CI_TEST_FILE": evil})
            subprocess.run(argv2, cwd=t, env={**os.environ, **env2}, check=True, capture_output=True)
            self.assertFalse(pwn.exists())

            with self.assertRaises(ValueError):
                build_test_command("pytest {file}", "../escape.py")

    def test_api_key_never_sent_to_guest(self) -> None:
        seen: list[dict[str, str]] = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen.append({k.lower(): v for k, v in self.headers.items()})
                raw = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_: Any) -> None:
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c = VmmClient(f"http://127.0.0.1:{srv.server_port}", api_key="top-secret")
            status, _ = c.guest_request_json(f"http://127.0.0.1:{srv.server_port}", "GET", "/health")
            self.assertEqual(status, 200)
            self.assertNotIn("authorization", seen[0])
            self.assertNotIn("x-api-key", seen[0])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_output_parsers_and_junit_xml(self) -> None:
        pq = "..F\nFAILED tests/test_x.py::test_bad - AssertionError: nope\n1 failed, 2 passed in 0.05s\n"
        p = parse_test_output(pq, "", exit_code=1, fmt="auto", file_path="tests/test_x.py")
        self.assertEqual((p["tests_passed"], p["tests_failed"]), (2, 1))
        b = parse_bun_test_output("(pass) ok [1.2ms]\n 1 pass\n", "")
        self.assertEqual(b["tests_passed"], 1)
        g = parse_generic_output("", "boom", exit_code=1)
        self.assertEqual(g["tests_failed"], 1)
        self.assertIn("p50", summarize_latencies([1.0, 2.0, 3.0]))

        with tempfile.TemporaryDirectory() as tmp:
            j = pathlib.Path(tmp) / "out.xml"
            write_junit_xml(
                j,
                suite_name="demo",
                results=[{"file": "tests/test_x.py", "ok": False, "exit_code": 1, "cases": p["cases"], "stdout": pq, "stderr": "", "guest_test_ms": 50.0}],
                total_wall_s=0.1,
            )
            root = ET.fromstring(j.read_text(encoding="utf-8"))
            self.assertEqual(root.attrib["failures"], "1")

            # Zero parsed tests must never fabricate a passing pytest count or green JUnit testcase.
            empty_p = parse_pytest_output("", "", exit_code=0, file_path="tests/test_empty.py")
            self.assertEqual(empty_p["tests_passed"], 0)
            self.assertEqual(empty_p["tests_failed"], 0)
            j_zero = pathlib.Path(tmp) / "zero.xml"
            write_junit_xml(
                j_zero,
                suite_name="demo",
                results=[
                    {
                        "file": "tests/test_empty.py",
                        "ok": True,
                        "exit_code": 0,
                        "cases": [],
                        "tests_passed": 0,
                        "tests_failed": 0,
                        "tests_skipped": 0,
                        "stdout": "",
                        "stderr": "",
                        "guest_test_ms": 5.0,
                    },
                    {
                        "file": "tests/test_skipped.py",
                        "ok": True,
                        "exit_code": 0,
                        "cases": [],
                        "tests_passed": 0,
                        "tests_failed": 0,
                        "tests_skipped": 2,
                        "stdout": "",
                        "stderr": "",
                        "guest_test_ms": 5.0,
                    },
                ],
                total_wall_s=0.1,
            )
            zroot = ET.fromstring(j_zero.read_text(encoding="utf-8"))
            self.assertEqual(zroot.attrib["tests"], "1")
            self.assertEqual(zroot.attrib["skipped"], "1")
            self.assertEqual(zroot.attrib["failures"], "0")

    def test_repo_tree_rejects_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            with self.assertRaises(ValueError):
                apply_changes(root, b"", ["../outside"])

    def test_composite_action_yml_works_at_repo_root(self) -> None:
        action_file = SCRIPT_DIR.parent.parent / "action.yml"
        self.assertTrue(action_file.is_file())
        text = action_file.read_text(encoding="utf-8")
        run_block = text.split("run: |", 1)[1].split("- name: Publish JUnit", 1)[0]
        self.assertNotIn("${{", run_block)
        self.assertNotIn("--api-key", run_block)

        py_src = run_block.split("python3 - <<'PY'\n", 1)[1].split("\n        PY", 1)[0]
        dedented = "\n".join(line[8:] if line.startswith("        ") else line for line in py_src.splitlines())
        with tempfile.TemporaryDirectory() as tmp:
            troot = pathlib.Path(tmp)
            stub = troot / "scripts" / "vers-ci"
            stub.mkdir(parents=True)
            (stub / "vers_ci.py").write_text(
                "import json, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "if '--json-out' in args:\n"
                "    p = pathlib.Path(args[args.index('--json-out') + 1])\n"
                "    p.parent.mkdir(parents=True, exist_ok=True)\n"
                "    p.write_text(json.dumps({'pr_snapshot': {'snapshot_id': 'snap_1'}, 'summary': {'files_passed': 2, 'files_failed': 0, 'files_errored': 0}}))\n",
                encoding="utf-8",
            )
            gh_out = troot / "gh_out.txt"
            proc = subprocess.run(
                [sys.executable, "-c", dedented],
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "VERS_CI_ACTION_PATH": str(troot),
                    "VERS_VMM_URL": "https://vers.sh",
                    "VERS_API_KEY": "tok",
                    "INPUT_MODE": "run",
                    "INPUT_REPO": ".",
                    "INPUT_PR_ID": "9",
                    "INPUT_JUNIT_XML": str(troot / "j.xml"),
                    "INPUT_METRICS_JSON": str(troot / "m.json"),
                    "GITHUB_OUTPUT": str(gh_out),
                },
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("snapshot-id=snap_1", gh_out.read_text(encoding="utf-8"))

    def test_oci_image_config_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "svc"
            repo.mkdir()
            write(
                repo,
                "vers-ci.toml",
                'project = "my-svc"\nimage = "ghcr.io/example/ci:v1"\nimage_size_mib = 4096\n',
            )
            cfg = vers_ci_config.load_config(repo)
            self.assertEqual(cfg.effective_template(), "vers-ci-my-svc")
            self.assertEqual(cfg.image, "ghcr.io/example/ci:v1")
            self.assertEqual(cfg.image_size_mib, 4096)

            overridden = vers_ci_config.apply_cli_overrides(
                cfg, vers_ci.build_parser().parse_args(["run", "--project", "other"])
            )
            self.assertEqual(overridden.effective_template(), "vers-ci-other")

            for bad in (
                'image_size_mib = 4096\n',
                'template = "default"\nimage = "ghcr.io/example/ci:v1"\n',
                '[pr.env]\nVERS_REGISTRY_PASSWORD = "secret"\n',
            ):
                write(repo, "vers-ci.toml", bad)
                with self.assertRaises(vers_ci_config.ConfigError):
                    vers_ci_config.load_config(repo)

    def test_oci_image_ingest_polling_409_and_digest_cache_roll(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            git(repo, "init", "-q")
            git(repo, "config", "user.email", "ci@example.com")
            git(repo, "config", "user.name", "CI")
            write(
                repo,
                "vers-ci.toml",
                'project = "oci"\n'
                'template = "oci-py"\n'
                'image = "ghcr.io/example/py:v1"\n'
                "image_size_mib = 2048\n"
                'setup = "true"\n'
                'test = "python3 -m unittest {file}"\n',
            )
            write(
                repo,
                "tests/test_ok.py",
                "import os, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_no_reg_secret(self):\n"
                "        self.assertNotIn('VERS_REGISTRY_PASSWORD', os.environ)\n",
            )
            git(repo, "add", ".")
            git(repo, "commit", "-q", "-m", "init")

            vmm = FakeVmm(tmp_path / "vmm")
            ingest_calls: list[dict[str, Any]] = []
            state = {"mode": "building", "polls": 0, "digest": "sha256:aaaa"}

            def fake_ingest_template(**kwargs: Any) -> dict[str, Any]:
                ingest_calls.append(kwargs)
                if state["mode"] == "conflict":
                    raise VmmError("already building", status=409)
                if state["mode"] == "ready":
                    return {"name": kwargs["name"], "status": "ready", "manifest_digest": state["digest"]}
                state["polls"] = 0
                return {"name": kwargs["name"], "status": "building"}

            def fake_get_template(name: str) -> dict[str, Any]:
                state["polls"] += 1
                if state["polls"] < 2:
                    return {"name": name, "status": "building"}
                return {"name": name, "status": "ready", "manifest_digest": state["digest"]}

            vmm.ingest_template = fake_ingest_template  # type: ignore[attr-defined]
            vmm.get_template = fake_get_template  # type: ignore[attr-defined]

            with (
                mock.patch.object(vers_ci, "VmmClient", return_value=vmm),
                mock.patch.object(vers_ci.time, "sleep", return_value=None),
                mock.patch.dict(
                    os.environ,
                    {"VERS_REGISTRY_USERNAME": "ci-bot", "VERS_REGISTRY_PASSWORD": "reg-secret"},
                ),
            ):
                self.assertEqual(vers_ci.main(["build-base", "--repo", str(repo), "--vmm-url", "http://fake"]), 0)
                self.assertEqual(ingest_calls[0]["username"], "ci-bot")
                self.assertEqual(ingest_calls[0]["password"], "reg-secret")
                self.assertEqual(ingest_calls[0]["size_mib"], 2048)

                # Concurrent 409 already-building polls until ready and reuses same-digest base.
                state["mode"] = "conflict"
                state["polls"] = 1
                self.assertEqual(vers_ci.main(["run", "--repo", str(repo), "--vmm-url", "http://fake"]), 0)
                self.assertIsNotNone(vmm.create_calls[1]["snapshot"])

                # Rolled digest forces a clean boot instead of reusing stale base snapshot.
                state["mode"] = "ready"
                state["digest"] = "sha256:bbbb"
                before = len(vmm.create_calls)
                self.assertEqual(vers_ci.main(["run", "--repo", str(repo), "--vmm-url", "http://fake"]), 0)
                self.assertIsNone(vmm.create_calls[before]["snapshot"])
                self.assertEqual(vmm.create_calls[before]["template"], "oci-py")

    def test_inspect_and_check_with_capabilities_and_fallback(self) -> None:
        caps_payload = {
            "ok": True,
            "compute": {
                "ram_mib": 2048,
                "vcpus": 2,
                "min_overlay_mb": 16,
                "max_overlay_mb": 1024,
                "max_dirty_disk_mib": 256,
                "max_tenant_sandboxes": 16,
            },
            "rate_limits": {"max_in_flight": 16, "rps": 200, "burst": 400},
            "templates": {
                "oci_ingest_enabled": True,
                "max_size_mib": 4096,
                "available": [{"name": "default", "status": "ready"}, {"name": "py-ci", "status": "ready"}],
            },
        }
        fallback = {"on": False}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                routes = {
                    "/v1/templates": (200, {"ok": True, "templates": caps_payload["templates"]["available"]}),
                    "/healthz": (200, {"ok": True, "ram_mib": 2048, "overlay_mb": 1024}),
                }
                if self.path == "/v1/capabilities" and not fallback["on"]:
                    code, data = 200, caps_payload
                else:
                    code, data = routes.get(self.path, (404, {"ok": False, "error": "not found"}))
                body = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_port}"
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(vers_ci.main(["inspect", "--vmm-url", url]), 0)
            self.assertEqual(json.loads(buf.getvalue())["compute"]["max_overlay_mb"], 1024)

            fallback["on"] = True
            buf_fb = io.StringIO()
            with contextlib.redirect_stdout(buf_fb):
                self.assertEqual(vers_ci.main(["inspect", "--vmm-url", url]), 0)
            self.assertTrue(json.loads(buf_fb.getvalue())["fallback"])
            fallback["on"] = False

            with tempfile.TemporaryDirectory() as tmp:
                repo = pathlib.Path(tmp) / "repo"
                repo.mkdir()
                git(repo, "init", "-q")
                git(repo, "config", "user.email", "ci@example.com")
                git(repo, "config", "user.name", "CI")
                write(repo, "tests/test_a.py", "def test_a(): assert True\n")
                write(
                    repo,
                    "vers-ci.toml",
                    'project = "chk"\ntemplate = "py-ci"\n[test]\npattern = "tests/test_*.py"\n'
                    'command = "pytest {file}"\nconcurrency = 8\n[sandbox]\noverlay_mb = 512\n',
                )
                git(repo, "add", ".")
                git(repo, "commit", "-q", "-m", "init")

                buf_ok = io.StringIO()
                with contextlib.redirect_stdout(buf_ok):
                    self.assertEqual(vers_ci.main(["check", "--repo", str(repo), "--vmm-url", url]), 0)
                self.assertTrue(json.loads(buf_ok.getvalue())["ok"])

                write(
                    repo,
                    "vers-ci.toml",
                    'project = "chk"\ntemplate = "py-ci"\n[test]\npattern = "tests/test_*.py"\n'
                    'command = "pytest {file}"\nconcurrency = 12\n[sandbox]\noverlay_mb = 2048\n',
                )
                buf_bad = io.StringIO()
                with contextlib.redirect_stdout(buf_bad):
                    self.assertEqual(vers_ci.main(["check", "--repo", str(repo), "--vmm-url", url]), 1)
                rep = json.loads(buf_bad.getvalue())
                self.assertTrue(any("max_overlay_mb" in e for e in rep["errors"]))
                self.assertTrue(any("max_in_flight" in w for w in rep["warnings"]))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_ensure_template_ready_retries_transient_poll_errors(self) -> None:
        cfg = vers_ci_config.VersCiConfig(
            project="retry-demo",
            template="oci-retry",
            image="ghcr.io/example/ci:v1",
            sandbox=vers_ci_config.SandboxConfig(prepare_timeout_secs=30),
        )

        class StubClient:
            def __init__(self, responses: list[Any]) -> None:
                self.responses = list(responses)
                self.poll_calls = 0

            def ingest_template(self, **_: Any) -> dict[str, Any]:
                return {"name": "oci-retry", "status": "building"}

            def get_template(self, name: str) -> dict[str, Any]:
                self.poll_calls += 1
                item = self.responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        # Retries network/timeout (status=None) and 503 until ready.
        client = StubClient(
            [
                VmmError("GET /v1/templates/oci-retry failed: TimeoutError: timed out", status=None),
                VmmError("GET /v1/templates/oci-retry -> HTTP 503: unavailable", status=503),
                {"name": "oci-retry", "status": "ready", "manifest_digest": "sha256:retryok"},
            ]
        )
        err_buf = io.StringIO()
        with (
            mock.patch.object(vers_ci.time, "sleep", return_value=None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err_buf),
        ):
            digest = vers_ci.ensure_template_ready(client, cfg)  # type: ignore[arg-type]
        self.assertEqual(digest, "sha256:retryok")
        self.assertEqual(client.poll_calls, 3)
        self.assertIn("Transient poll error", err_buf.getvalue())

        # Non-transient 404 aborts immediately without retrying.
        client_404 = StubClient(
            [
                VmmError("not found", status=404),
                {"name": "oci-retry", "status": "ready", "manifest_digest": "sha256:nope"},
            ]
        )
        with (
            mock.patch.object(vers_ci.time, "sleep", return_value=None),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(VmmError) as ctx_404,
        ):
            vers_ci.ensure_template_ready(client_404, cfg)  # type: ignore[arg-type]
        self.assertEqual(ctx_404.exception.status, 404)
        self.assertEqual(client_404.poll_calls, 1)

    def test_cargo_output_parser_autodetect_and_junit_xml(self) -> None:
        # Config + CLI accept junit_format = "cargo".
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            write(repo, "vers-ci.toml", '[test]\njunit_format = "cargo"\n')
            cfg = vers_ci_config.load_config(repo)
            self.assertEqual(cfg.test.junit_format, "cargo")
        parsed_cli = vers_ci.build_parser().parse_args(["run", "--junit-format", "cargo"])
        self.assertEqual(parsed_cli.junit_format, "cargo")

        # Multi-binary passing + ignored run with ANSI escapes and `finished in ...s`.
        pass_out = (
            "running 3 tests\n"
            "test unit::test_alpha ... \x1b[32mok\x1b[0m\n"
            "test unit::test_beta ... \x1b[32mok\x1b[0m\n"
            "test unit::test_slow ... \x1b[33mignored\x1b[0m, needs network\n"
            "\n"
            "test result: \x1b[32mok\x1b[0m. 2 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.01s\n"
            "running 1 test\n"
            "test doc::test_gamma ... ok\n"
            "\n"
            "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.02s\n"
        )
        p_pass = parse_test_output(pass_out, "", exit_code=0, fmt="auto", file_path="tests/integration.rs")
        self.assertEqual((p_pass["tests_passed"], p_pass["tests_failed"], p_pass["tests_skipped"]), (3, 0, 1))
        self.assertEqual([c["status"] for c in p_pass["cases"]], ["pass", "pass", "skip", "pass"])
        self.assertEqual(p_pass["cases"][2]["message"], "needs network")

        # Failing run with mixed pass/fail/ignored cases + JUnit XML emission.
        fail_out = (
            "running 3 tests\n"
            "test api::test_ok ... ok\n"
            "test api::test_broken ... FAILED\n"
            "test api::test_skip ... ignored\n"
            "\n"
            "test result: FAILED. 1 passed; 1 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.05s\n"
        )
        p_fail = parse_cargo_test_output(fail_out, "error: test failed", exit_code=101, file_path="tests/api.rs")
        self.assertEqual((p_fail["tests_passed"], p_fail["tests_failed"], p_fail["tests_skipped"]), (1, 1, 1))

        # Auto-detect via command_hint on compile failure (non-zero exit, 0 parsed failures -> tests_failed=1).
        p_compile_err = parse_test_output(
            "",
            "error[E0425]: cannot find value `x`",
            exit_code=101,
            fmt="auto",
            file_path="tests/api.rs",
            command_hint="cargo test --test api",
        )
        self.assertEqual((p_compile_err["tests_passed"], p_compile_err["tests_failed"]), (0, 1))

        # Anti-false-pass: 0-test exit-0 run produces 0 passed and 0 JUnit passing testcases.
        zero_out = (
            "running 0 tests\n\n"
            "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s\n"
        )
        p_zero = parse_test_output(zero_out, "", exit_code=0, fmt="auto", file_path="tests/empty.rs")
        self.assertEqual((p_zero["tests_passed"], p_zero["tests_failed"], p_zero["tests_skipped"]), (0, 0, 0))
        self.assertEqual(p_zero["cases"], [])

        p_empty_hint = parse_test_output("", "", exit_code=0, fmt="auto", command_hint="cargo test --test empty")
        self.assertEqual((p_empty_hint["tests_passed"], p_empty_hint["tests_failed"]), (0, 0))

        with tempfile.TemporaryDirectory() as tmp:
            j_fail = pathlib.Path(tmp) / "cargo-fail.xml"
            write_junit_xml(
                j_fail,
                suite_name="rust-suite",
                results=[
                    {
                        "file": "tests/api.rs",
                        "ok": False,
                        "exit_code": 101,
                        "cases": p_fail["cases"],
                        "tests_passed": p_fail["tests_passed"],
                        "tests_failed": p_fail["tests_failed"],
                        "tests_skipped": p_fail["tests_skipped"],
                        "stdout": fail_out,
                        "stderr": "error: test failed",
                        "guest_test_ms": 50.0,
                    },
                    {
                        "file": "tests/empty.rs",
                        "ok": True,
                        "exit_code": 0,
                        "cases": p_zero["cases"],
                        "tests_passed": p_zero["tests_passed"],
                        "tests_failed": p_zero["tests_failed"],
                        "tests_skipped": p_zero["tests_skipped"],
                        "stdout": zero_out,
                        "stderr": "",
                        "guest_test_ms": 5.0,
                    },
                ],
                total_wall_s=0.1,
            )
            root = ET.fromstring(j_fail.read_text(encoding="utf-8"))
            # 3 cases from tests/api.rs (1 pass, 1 fail, 1 skip); 0 fabricated from tests/empty.rs.
            self.assertEqual(root.attrib["tests"], "3")
            self.assertEqual(root.attrib["failures"], "1")
            self.assertEqual(root.attrib["skipped"], "1")
            self.assertEqual(root.attrib["errors"], "0")


if __name__ == "__main__":
    unittest.main()
