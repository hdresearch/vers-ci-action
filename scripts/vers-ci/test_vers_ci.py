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
                    "VERS_VMM_URL": "https://burst.vers.sh",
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

    def test_oci_template_config_validation_and_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "svc"
            repo.mkdir()
            write(
                repo,
                "vers-ci.toml",
                'project = "my-svc"\n'
                'image = "ghcr.io/example/ci:v1"\n'
                'setup = "true"\n'
                'test = "pytest {file}"\n',
            )
            cfg = vers_ci_config.load_config(repo)
            self.assertEqual(cfg.template, "vers-ci-my-svc")
            self.assertIsNotNone(cfg.template_ingest)
            assert cfg.template_ingest is not None
            self.assertEqual(cfg.template_ingest.image, "ghcr.io/example/ci:v1")

            # Explicit [template] table with size_mib & format
            write(
                repo,
                "vers-ci.toml",
                'project = "my-svc"\n'
                'test = "pytest {file}"\n'
                "[template]\n"
                'name = "custom-pg"\n'
                'image = "ghcr.io/example/pg:v2"\n'
                "size_mib = 4096\n"
                'format = "erofs"\n'
                "force_rebuild = true\n",
            )
            cfg2 = vers_ci_config.load_config(repo)
            self.assertEqual(cfg2.template, "custom-pg")
            assert cfg2.template_ingest is not None
            self.assertEqual(cfg2.template_ingest.size_mib, 4096)
            self.assertEqual(cfg2.template_ingest.format, "erofs")
            self.assertTrue(cfg2.template_ingest.force_rebuild)

            # Reject credentials in [template]
            write(
                repo,
                "vers-ci.toml",
                '[template]\nimage = "ghcr.io/example/priv:v1"\npassword = "secret"\n',
            )
            with self.assertRaises(vers_ci_config.ConfigError):
                vers_ci_config.load_config(repo)

            # Reject VERS_REGISTRY_PASSWORD in [pr.env]
            write(
                repo,
                "vers-ci.toml",
                '[pr.env]\nVERS_REGISTRY_PASSWORD = "secret"\n',
            )
            with self.assertRaises(vers_ci_config.ConfigError):
                vers_ci_config.load_config(repo)

            # Reject template.name = "default" with image
            write(
                repo,
                "vers-ci.toml",
                '[template]\nname = "default"\nimage = "ghcr.io/example/ci:v1"\n',
            )
            with self.assertRaises(vers_ci_config.ConfigError):
                vers_ci_config.load_config(repo)

            # Reject mixing top-level image and [template].image
            write(
                repo,
                "vers-ci.toml",
                'image = "ghcr.io/a:1"\n[template]\nimage = "ghcr.io/b:2"\n',
            )
            with self.assertRaises(vers_ci_config.ConfigError):
                vers_ci_config.load_config(repo)

    def test_oci_template_ingest_polling_and_digest_cache_key_roll(self) -> None:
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
                'project = "oci-demo"\n'
                "[template]\n"
                'name = "oci-py"\n'
                'image = "ghcr.io/example/py:latest"\n'
                "size_mib = 2048\n"
                'format = "erofs"\n'
                "[base]\n"
                'setup_cmd = "true"\n'
                "[test]\n"
                'pattern = "tests/test_*.py"\n'
                'command = "python3 -m unittest {file}"\n'
                'junit_format = "generic"\n',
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
            state = {"polls": 0, "digest": "sha256:aaaa1111"}

            def fake_ingest_template(**kwargs: Any) -> dict[str, Any]:
                ingest_calls.append(kwargs)
                state["polls"] = 0
                return {"name": kwargs["name"], "image": kwargs["image"], "status": "building"}

            def fake_get_template(name: str) -> dict[str, Any]:
                state["polls"] += 1
                if state["polls"] == 1:
                    return {"name": name, "image": "ghcr.io/example/py:latest", "status": "building"}
                return {
                    "name": name,
                    "image": "ghcr.io/example/py:latest",
                    "status": "ready",
                    "manifest_digest": state["digest"],
                }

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
                rc_base = vers_ci.main(["build-base", "--repo", str(repo), "--vmm-url", "http://fake"])
                self.assertEqual(rc_base, 0)
                self.assertEqual(len(ingest_calls), 1)
                self.assertEqual(ingest_calls[0]["username"], "ci-bot")
                self.assertEqual(ingest_calls[0]["password"], "reg-secret")
                self.assertEqual(ingest_calls[0]["size_mib"], 2048)
                self.assertEqual(ingest_calls[0]["fmt"], "erofs")
                self.assertEqual(vmm.create_calls[0]["template"], "oci-py")

                # Warm PR run with same digest reuses base snapshot without re-ingesting.
                state["polls"] = 2
                rc_run1 = vers_ci.main(["run", "--repo", str(repo), "--vmm-url", "http://fake"])
                self.assertEqual(rc_run1, 0)
                self.assertEqual(len(ingest_calls), 1)
                # PR staging sandbox resumed base snapshot (not cold template)
                self.assertIsNotNone(vmm.create_calls[1]["snapshot"])

                # When manifest_digest rolls, cache key changes so PR starts clean from template.
                state["digest"] = "sha256:bbbb2222"
                before_creates = len(vmm.create_calls)
                rc_run2 = vers_ci.main(["run", "--repo", str(repo), "--vmm-url", "http://fake"])
                self.assertEqual(rc_run2, 0)
                self.assertIsNone(vmm.create_calls[before_creates]["snapshot"])
                self.assertEqual(vmm.create_calls[before_creates]["template"], "oci-py")

    def test_inspect_and_check_against_capabilities_and_fallback(self) -> None:
        caps_payload = {
            "ok": True,
            "compute": {
                "ram_mib": 2048,
                "vcpus": 2,
                "min_overlay_mb": 16,
                "max_overlay_mb": 1024,
                "max_dirty_disk_mib": 256,
                "max_session_ram_mib": 2048,
                "max_tenant_snapshot_ram_mib": 8192,
                "max_tenant_sandboxes": 16,
                "max_tenant_snapshots": 32,
            },
            "rate_limits": {"max_in_flight": 16, "rps": 200, "burst": 400},
            "templates": {
                "oci_ingest_enabled": True,
                "default_format": "erofs",
                "min_size_mib": 32,
                "max_size_mib": 4096,
                "max_templates_per_tenant": 32,
                "available": [
                    {"name": "default", "status": "ready"},
                    {"name": "py-ci", "status": "ready", "image": "ghcr.io/example/py:v1"},
                ],
            },
        }
        mode_flag = {"fallback": False}

        class CapHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/v1/capabilities" and not mode_flag["fallback"]:
                    body = json.dumps(caps_payload).encode()
                    self.send_response(200)
                elif self.path == "/v1/templates":
                    body = json.dumps({"ok": True, "templates": caps_payload["templates"]["available"]}).encode()
                    self.send_response(200)
                elif self.path == "/healthz":
                    body = json.dumps({"ok": True, "ram_mib": 2048, "vcpus": 2, "overlay_mb": 1024}).encode()
                    self.send_response(200)
                else:
                    body = json.dumps({"ok": False, "error": "not found"}).encode()
                    self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), CapHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        url = f"http://127.0.0.1:{srv.server_port}"
        try:
            # 1. inspect --json on /v1/capabilities
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = vers_ci.main(["inspect", "--vmm-url", url, "--json"])
            self.assertEqual(rc, 0)
            insp = json.loads(buf.getvalue())
            self.assertEqual(insp["compute"]["max_overlay_mb"], 1024)
            self.assertEqual(insp["rate_limits"]["max_in_flight"], 16)
            self.assertTrue(insp["templates"]["oci_ingest_enabled"])

            # 2. inspect --json fallback when endpoint lacks /v1/capabilities
            mode_flag["fallback"] = True
            buf_fb = io.StringIO()
            with contextlib.redirect_stdout(buf_fb):
                rc_fb = vers_ci.main(["inspect", "--vmm-url", url, "--json"])
            self.assertEqual(rc_fb, 0)
            insp_fb = json.loads(buf_fb.getvalue())
            self.assertTrue(insp_fb["fallback"])
            self.assertEqual(insp_fb["compute"]["max_overlay_mb"], 1024)
            mode_flag["fallback"] = False

            # 3. check against valid config, oversized overlay, and concurrency warning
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
                    'project = "chk"\n'
                    'template = "py-ci"\n'
                    "[test]\n"
                    'pattern = "tests/test_*.py"\n'
                    'command = "pytest {file}"\n'
                    "concurrency = 8\n"
                    "[sandbox]\n"
                    "overlay_mb = 512\n",
                )
                git(repo, "add", ".")
                git(repo, "commit", "-q", "-m", "init")

                buf_ok = io.StringIO()
                with contextlib.redirect_stdout(buf_ok):
                    rc_ok = vers_ci.main(["check", "--repo", str(repo), "--vmm-url", url, "--json"])
                self.assertEqual(rc_ok, 0)
                rep_ok = json.loads(buf_ok.getvalue())
                self.assertTrue(rep_ok["ok"])
                self.assertEqual(rep_ok["files_matched"], 1)
                self.assertEqual(rep_ok["errors"], [])
                self.assertEqual(rep_ok["warnings"], [])

                # Exceed max_overlay_mb -> error (rc=1)
                write(
                    repo,
                    "vers-ci.toml",
                    'project = "chk"\n'
                    'template = "py-ci"\n'
                    "[test]\n"
                    'pattern = "tests/test_*.py"\n'
                    'command = "pytest {file}"\n'
                    "concurrency = 12\n"
                    "[sandbox]\n"
                    "overlay_mb = 2048\n",
                )
                buf_bad = io.StringIO()
                with contextlib.redirect_stdout(buf_bad):
                    rc_bad = vers_ci.main(["check", "--repo", str(repo), "--vmm-url", url, "--json"])
                self.assertEqual(rc_bad, 1)
                rep_bad = json.loads(buf_bad.getvalue())
                self.assertFalse(rep_bad["ok"])
                self.assertTrue(any("max_overlay_mb" in e for e in rep_bad["errors"]))
                self.assertTrue(any("max_in_flight" in w for w in rep_bad["warnings"]))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
