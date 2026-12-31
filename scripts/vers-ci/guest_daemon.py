#!/usr/bin/env python3
"""In-guest warm-RAM test daemon for vers-ci.

Self-bootstraps inside any Burst / vers-vmm micro-VM template and serves HTTP on `0.0.0.0:8080`:
  1. The runner compares `GET /manifest` with its checkout, uploads changed files (`POST /upload`),
     and calls `POST /sync` to synchronize the repo and run `base.setup_cmd` / `pr.prep_cmd`.
  2. The runner snapshots the sandbox (warm RAM + background services + tmpfs state).
  3. In each 1-file-per-VM clone of a PR's snapshot, `POST /run` executes one test file and
     returns structured test & timing telemetry.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from repo_tree import _check_relative, apply_changes, read_tree, tree_digest


# Bun test output matchers (handles ANSI-stripped lines).
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_CASE_LINE_RE = re.compile(
    r"^\((pass|fail|skip)\)\s+(.+?)(?:\s+\[([0-9.]+)\s*(ms|s|us)\])?\s*$"
)
_SUMMARY_PASS_RE = re.compile(r"^\s*(\d+)\s+pass\s*$")
_SUMMARY_FAIL_RE = re.compile(r"^\s*(\d+)\s+fail\s*$")
_SUMMARY_SKIP_RE = re.compile(r"^\s*(\d+)\s+skip\s*$")

# Pytest output matchers.
_PYTEST_VERBOSE_RE = re.compile(
    r"^(\S+::\S+)\s+(PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)\b(?:\s*\((.*?)\))?"
)
_PYTEST_SHORT_FAIL_RE = re.compile(r"^(FAILED|ERROR)\s+(\S+::\S+)(?:\s+-\s+(.*))?$")
_PYTEST_SUMMARY_LINE_RE = re.compile(r"\bin\s+[0-9.]+s\b")
_PYTEST_COUNT_RE = re.compile(r"\b(\d+)\s+(passed|failed|skipped|errors?|xfailed|xpassed)\b")

# Cargo / Rust libtest output matchers.
_CARGO_CASE_RE = re.compile(
    r"^test\s+(.+?)\s+\.\.\.\s+(ok|FAILED|ignored)(?:,\s*(.*?))?(?:\s+<([0-9.]+)s>)?\s*$"
)
_CARGO_SUMMARY_RE = re.compile(
    r"^test result:\s+(ok|FAILED)\.\s+(\d+)\s+passed;\s+(\d+)\s+failed;\s+(\d+)\s+ignored;"
)

# Shell syntax indicators for test.command templates (checked BEFORE substituting {file}).
_SHELL_META_RE = re.compile(r"(?:&&|\|\||[;|><`\n]|\$\()")
_LEADING_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SECRET_ENV_KEYS = ("VERS_API_KEY", "VERS_REGISTRY_USERNAME", "VERS_REGISTRY_PASSWORD")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _shell_bin() -> str:
    return shutil.which("bash") or shutil.which("sh") or "/bin/sh"


def build_test_command(
    command_template: str | list[str], rel_file: str
) -> tuple[list[str], dict[str, str]]:
    """Substitute `{file}` into `command_template` without any shell injection risk."""
    if "\0" in rel_file or "\n" in rel_file or "\r" in rel_file:
        raise ValueError(f"Invalid control character in test file path: {rel_file!r}")
    _check_relative(rel_file)

    if isinstance(command_template, list):
        replaced = False
        argv: list[str] = []
        for token in command_template:
            if "{file}" in token:
                argv.append(token.replace("{file}", rel_file))
                replaced = True
            else:
                argv.append(token)
        if not replaced:
            argv.append(rel_file)
        return argv, {}

    tmpl = command_template.strip()
    if not tmpl:
        raise ValueError("Empty test command template")

    uses_shell = bool(_SHELL_META_RE.search(tmpl) or _LEADING_ENV_ASSIGN_RE.match(tmpl))
    if not uses_shell:
        tokens = shlex.split(tmpl)
        if not tokens:
            raise ValueError("Empty test command template")
        replaced = False
        argv = []
        for token in tokens:
            if "{file}" in token:
                argv.append(token.replace("{file}", rel_file))
                replaced = True
            else:
                argv.append(token)
        if not replaced:
            argv.append(rel_file)
        return argv, {}

    if "{file}" in tmpl:
        rendered = (
            tmpl.replace('"{file}"', '"$VERS_CI_TEST_FILE"')
            .replace("'{file}'", '"$VERS_CI_TEST_FILE"')
            .replace("{file}", '"$VERS_CI_TEST_FILE"')
        )
    else:
        rendered = f'{tmpl} "$VERS_CI_TEST_FILE"'
    return [_shell_bin(), "-c", rendered, "--", rel_file], {"VERS_CI_TEST_FILE": rel_file}


def parse_bun_test_output(stdout: str, stderr: str) -> dict[str, Any]:
    combined = _strip_ansi(stdout + "\n" + stderr)
    cases: list[dict[str, Any]] = []
    tests_passed = 0
    tests_failed = 0
    tests_skipped = 0

    for raw_line in combined.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_case = _CASE_LINE_RE.match(line)
        if m_case:
            status, name, dur_str, unit = m_case.groups()
            dur_ms = 0.0
            if dur_str:
                val = float(dur_str)
                if unit == "s":
                    dur_ms = val * 1000.0
                elif unit == "us":
                    dur_ms = val / 1000.0
                else:
                    dur_ms = val
            cases.append({"status": status, "name": name.strip(), "duration_ms": round(dur_ms, 3)})
            continue
        m_pass = _SUMMARY_PASS_RE.match(line)
        if m_pass:
            tests_passed = int(m_pass.group(1))
            continue
        m_fail = _SUMMARY_FAIL_RE.match(line)
        if m_fail:
            tests_failed = int(m_fail.group(1))
            continue
        m_skip = _SUMMARY_SKIP_RE.match(line)
        if m_skip:
            tests_skipped = int(m_skip.group(1))
            continue

    if tests_passed == 0 and tests_failed == 0 and cases:
        tests_passed = sum(1 for c in cases if c["status"] == "pass")
        tests_failed = sum(1 for c in cases if c["status"] == "fail")
        tests_skipped = sum(1 for c in cases if c["status"] == "skip")

    return {
        "cases": cases,
        "tests_passed": tests_passed,
        "tests_failed": tests_failed,
        "tests_skipped": tests_skipped,
    }


def parse_pytest_output(
    stdout: str, stderr: str, exit_code: int = 0, file_path: str = ""
) -> dict[str, Any]:
    combined = _strip_ansi(stdout + "\n" + stderr)
    cases: list[dict[str, Any]] = []
    case_by_name: dict[str, dict[str, Any]] = {}
    tests_passed = 0
    tests_failed = 0
    tests_skipped = 0

    status_map = {
        "PASSED": "pass",
        "FAILED": "fail",
        "SKIPPED": "skip",
        "ERROR": "error",
        "XFAIL": "skip",
        "XPASS": "pass",
    }

    for raw_line in combined.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_verb = _PYTEST_VERBOSE_RE.match(line)
        if m_verb:
            nodeid, raw_status, reason = m_verb.groups()
            name = nodeid.split("::", 1)[1] if "::" in nodeid else nodeid
            entry: dict[str, Any] = {
                "status": status_map[raw_status],
                "name": name,
                "duration_ms": 0.0,
            }
            if reason:
                entry["message"] = reason.strip()
            cases.append(entry)
            case_by_name[nodeid] = entry
            continue

        m_short = _PYTEST_SHORT_FAIL_RE.match(line)
        if m_short:
            raw_status, nodeid, msg = m_short.groups()
            name = nodeid.split("::", 1)[1] if "::" in nodeid else nodeid
            mapped = "error" if raw_status == "ERROR" else "fail"
            if nodeid in case_by_name:
                if msg:
                    case_by_name[nodeid]["message"] = msg.strip()
            else:
                entry = {"status": mapped, "name": name, "duration_ms": 0.0}
                if msg:
                    entry["message"] = msg.strip()
                cases.append(entry)
                case_by_name[nodeid] = entry
            continue

        if _PYTEST_SUMMARY_LINE_RE.search(line):
            counts = {label: int(num) for num, label in _PYTEST_COUNT_RE.findall(line)}
            if counts:
                tests_passed = counts.get("passed", 0) + counts.get("xpassed", 0)
                tests_failed = (
                    counts.get("failed", 0)
                    + counts.get("error", 0)
                    + counts.get("errors", 0)
                )
                tests_skipped = counts.get("skipped", 0) + counts.get("xfailed", 0)

    if tests_passed == 0 and tests_failed == 0 and tests_skipped == 0:
        if cases:
            tests_passed = sum(1 for c in cases if c["status"] == "pass")
            tests_failed = sum(1 for c in cases if c["status"] in ("fail", "error"))
            tests_skipped = sum(1 for c in cases if c["status"] == "skip")
        elif exit_code != 0:
            tests_failed = 1

    if cases and tests_passed > sum(1 for c in cases if c["status"] == "pass"):
        missing_pass = tests_passed - sum(1 for c in cases if c["status"] == "pass")
        cases.insert(
            0,
            {
                "status": "pass",
                "name": f"{file_path or 'pytest'} ({missing_pass} passed)",
                "duration_ms": 0.0,
            },
        )

    return {
        "cases": cases,
        "tests_passed": tests_passed,
        "tests_failed": tests_failed,
        "tests_skipped": tests_skipped,
    }


def parse_cargo_test_output(
    stdout: str, stderr: str, exit_code: int = 0, file_path: str = ""
) -> dict[str, Any]:
    _ = file_path
    combined = _strip_ansi(stdout + "\n" + stderr)
    cases: list[dict[str, Any]] = []
    tests_passed = 0
    tests_failed = 0
    tests_skipped = 0
    saw_summary = False
    summary_failed = False

    status_map = {"ok": "pass", "FAILED": "fail", "ignored": "skip"}

    for raw_line in combined.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_case = _CARGO_CASE_RE.match(line)
        if m_case:
            name, raw_status, reason, dur_s = m_case.groups()
            entry: dict[str, Any] = {
                "status": status_map[raw_status],
                "name": name.strip(),
                "duration_ms": round(float(dur_s) * 1000.0, 3) if dur_s else 0.0,
            }
            if reason:
                entry["message"] = reason.strip()
            cases.append(entry)
            continue

        m_sum = _CARGO_SUMMARY_RE.match(line)
        if m_sum:
            saw_summary = True
            res_status, p_str, f_str, i_str = m_sum.groups()
            tests_passed += int(p_str)
            tests_failed += int(f_str)
            tests_skipped += int(i_str)
            if res_status == "FAILED":
                summary_failed = True

    if not saw_summary and cases:
        tests_passed = sum(1 for c in cases if c["status"] == "pass")
        tests_failed = sum(1 for c in cases if c["status"] == "fail")
        tests_skipped = sum(1 for c in cases if c["status"] == "skip")

    if (exit_code != 0 or summary_failed) and tests_failed == 0:
        tests_failed = 1

    return {
        "cases": cases,
        "tests_passed": tests_passed,
        "tests_failed": tests_failed,
        "tests_skipped": tests_skipped,
    }


def parse_generic_output(
    stdout: str, stderr: str, exit_code: int = 0, file_path: str = ""
) -> dict[str, Any]:
    _ = (stdout, stderr, file_path)
    return {
        "cases": [],
        "tests_passed": 1 if exit_code == 0 else 0,
        "tests_failed": 0 if exit_code == 0 else 1,
        "tests_skipped": 0,
    }


def parse_test_output(
    stdout: str,
    stderr: str,
    exit_code: int = 0,
    *,
    fmt: str = "auto",
    file_path: str = "",
    command_hint: str | list[str] | None = None,
) -> dict[str, Any]:
    if fmt == "bun":
        return parse_bun_test_output(stdout, stderr)
    if fmt == "pytest":
        return parse_pytest_output(stdout, stderr, exit_code=exit_code, file_path=file_path)
    if fmt == "cargo":
        return parse_cargo_test_output(stdout, stderr, exit_code=exit_code, file_path=file_path)
    if fmt == "generic":
        return parse_generic_output(stdout, stderr, exit_code=exit_code, file_path=file_path)

    combined = _strip_ansi(stdout + "\n" + stderr)
    lines = [line.strip() for line in combined.splitlines()]
    if any(
        _CASE_LINE_RE.match(line)
        or _SUMMARY_PASS_RE.match(line)
        or _SUMMARY_FAIL_RE.match(line)
        for line in lines
    ):
        return parse_bun_test_output(stdout, stderr)

    if any(
        _CARGO_CASE_RE.match(line) or _CARGO_SUMMARY_RE.match(line)
        for line in lines
    ):
        return parse_cargo_test_output(stdout, stderr, exit_code=exit_code, file_path=file_path)

    if any(
        _PYTEST_VERBOSE_RE.match(line)
        or _PYTEST_SHORT_FAIL_RE.match(line)
        or (_PYTEST_SUMMARY_LINE_RE.search(line) and _PYTEST_COUNT_RE.search(line))
        for line in lines
    ):
        return parse_pytest_output(stdout, stderr, exit_code=exit_code, file_path=file_path)

    hint = " ".join(command_hint) if isinstance(command_hint, list) else str(command_hint or "")
    if re.search(r"\bbun\b", hint):
        return parse_bun_test_output(stdout, stderr)
    if re.search(r"\bcargo\b", hint):
        return parse_cargo_test_output(stdout, stderr, exit_code=exit_code, file_path=file_path)
    if re.search(r"\bpytest\b", hint):
        return parse_pytest_output(stdout, stderr, exit_code=exit_code, file_path=file_path)
    return parse_generic_output(stdout, stderr, exit_code=exit_code, file_path=file_path)


class GuestDaemonState:
    def __init__(
        self,
        *,
        repo_root: str,
        state_file: str = "",
        upload_path: str = "/tmp/vers-ci-sync.tar.gz",
    ) -> None:
        self.repo_root = os.path.abspath(repo_root)
        self.upload_path = upload_path
        os.makedirs(self.repo_root, exist_ok=True)
        state_path = pathlib.Path(state_file) if state_file else None
        if state_path and state_path.is_file():
            baked = json.loads(state_path.read_text(encoding="utf-8"))
            self.rootfs_key = str(baked.get("rootfs_key", "generic"))
            self.paths = list(baked.get("paths", []))
            self.keys = dict(baked.get("keys", {}))
        else:
            self.rootfs_key = "generic"
            self.paths = []
            self.keys = {}
        self.synced_tree: str | None = None
        self.lock = threading.Lock()

    def base_test_env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in _SECRET_ENV_KEYS}
        env.update(
            {
                "HOME": env.get("HOME", "/root"),
                "CI": "true",
                "VERS_CI_REPO_ROOT": self.repo_root,
            }
        )
        return env

    def _run_shell_command(
        self, label: str, cmd: str, *, cwd: str, env: dict[str, str], timeout: float = 300.0
    ) -> dict[str, Any]:
        """Run a setup/prep shell command writing logs to files so background daemons never hang pipes."""
        print(f"[sync] {label}: ({cwd}) {cmd}", flush=True)
        safe_env = {str(k): str(v) for k, v in env.items() if str(k) not in _SECRET_ENV_KEYS}
        with (
            tempfile.TemporaryFile(mode="w+b") as out_fh,
            tempfile.TemporaryFile(mode="w+b") as err_fh,
        ):
            proc = subprocess.Popen(
                [_shell_bin(), "-c", cmd],
                cwd=cwd,
                env=safe_env,
                stdin=subprocess.DEVNULL,
                stdout=out_fh,
                stderr=err_fh,
            )
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                proc.wait()
                out_fh.seek(0)
                err_fh.seek(0)
                stdout = out_fh.read().decode("utf-8", errors="replace")
                stderr = err_fh.read().decode("utf-8", errors="replace")
                raise RuntimeError(
                    f"{label} timed out after {timeout:.0f}s:\n"
                    f"STDOUT:\n{stdout[-4000:]}\nSTDERR:\n{stderr[-4000:]}"
                ) from exc
            out_fh.seek(0)
            err_fh.seek(0)
            stdout = out_fh.read().decode("utf-8", errors="replace")
            stderr = err_fh.read().decode("utf-8", errors="replace")
        if rc != 0:
            raise RuntimeError(
                f"{label} failed (rc={rc}):\n"
                f"STDOUT:\n{stdout[-4000:]}\nSTDERR:\n{stderr[-4000:]}"
            )
        return {"exit_code": rc, "stdout": stdout[-8000:], "stderr": stderr[-8000:]}

    def manifest(self) -> dict[str, Any]:
        with self.lock:
            return {
                "rootfs_key": self.rootfs_key,
                "tree": read_tree(pathlib.Path(self.repo_root), self.paths),
                "keys": self.keys,
            }

    def upload(self, offset: int, chunk: bytes) -> None:
        with self.lock, open(self.upload_path, "wb" if offset == 0 else "ab") as fh:
            if fh.tell() != offset:
                raise ValueError(f"Expected upload offset {fh.tell()}, got {offset}")
            fh.write(chunk)

    def sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply an uploaded bundle, check that the result is the runner's checkout, and run setup/prep."""
        root = pathlib.Path(self.repo_root)
        timings: dict[str, float] = {}
        with self.lock:
            self.synced_tree = None
            t0 = time.monotonic()
            upload = pathlib.Path(self.upload_path)
            raw = upload.read_bytes()
            upload.unlink()
            size = int(payload["changes_bytes"])
            changes = json.loads(raw[:size])
            apply_changes(root, raw[size:], changes["deleted"])
            self.paths = changes["paths"]
            digest = tree_digest(read_tree(root, self.paths))
            if digest != payload["tree_digest"]:
                raise RuntimeError("Guest files don't match the checkout after syncing")
            timings["files"] = round((time.monotonic() - t0) * 1000.0, 2)

            setup_cmd = payload.get("setup_cmd")
            prep_cmd = payload.get("prep_cmd")
            base_env = {k: v for k, v in os.environ.items() if k not in _SECRET_ENV_KEYS}
            base_env["VERS_CI_REPO_ROOT"] = self.repo_root
            for k, v in (payload.get("setup_env") or {}).items():
                if str(k) not in _SECRET_ENV_KEYS:
                    base_env[str(k)] = str(v)

            if setup_cmd:
                t0 = time.monotonic()
                self._run_shell_command(
                    "Base setup",
                    str(setup_cmd),
                    cwd=self.repo_root,
                    env=base_env,
                    timeout=float(payload.get("setup_timeout_secs", 540.0)),
                )
                timings["setup"] = round((time.monotonic() - t0) * 1000.0, 2)

            if prep_cmd:
                t0 = time.monotonic()
                prep_env = self.base_test_env()
                for k, v in (payload.get("prep_env") or {}).items():
                    if str(k) != "VERS_API_KEY":
                        prep_env[str(k)] = str(v)
                self._run_shell_command(
                    "PR prep",
                    str(prep_cmd),
                    cwd=self.repo_root,
                    env=prep_env,
                    timeout=float(payload.get("prep_timeout_secs", 540.0)),
                )
                timings["prep"] = round((time.monotonic() - t0) * 1000.0, 2)

            self.keys = dict(payload.get("keys") or {})
            self.synced_tree = digest
            return {"ok": True, "timings_ms": timings}

    def run_test_file(self, payload: dict[str, Any]) -> dict[str, Any]:
        rel_file = str(payload["file"]).lstrip("/")
        _check_relative(rel_file)
        timeout_secs = int(payload.get("timeout_secs", 120))
        extra_env = payload.get("extra_env") or {}
        custom_cmd = payload.get("command")
        command_template = payload.get("command_template")
        junit_format = str(payload.get("junit_format") or "auto")

        env = self.base_test_env()
        for k, v in extra_env.items():
            if str(k) != "VERS_API_KEY":
                env[str(k)] = str(v)

        if command_template is not None:
            argv, cmd_env = build_test_command(command_template, rel_file)
            env.update(cmd_env)
            command_hint: str | list[str] | None = command_template
        elif custom_cmd:
            argv = [str(x) for x in custom_cmd]
            command_hint = argv
        else:
            raise ValueError("No test command configured (set `test` / `[test].command` in vers-ci.toml or --test-command)")

        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                argv,
                cwd=self.repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_secs,
            )
            guest_test_ms = (time.monotonic() - t0) * 1000.0
            parsed = parse_test_output(
                proc.stdout,
                proc.stderr,
                proc.returncode,
                fmt=junit_format,
                file_path=rel_file,
                command_hint=command_hint,
            )
            return {
                "ok": proc.returncode == 0 and parsed["tests_failed"] == 0,
                "exit_code": proc.returncode,
                "file": rel_file,
                "guest_test_ms": round(guest_test_ms, 3),
                "tests_passed": parsed["tests_passed"],
                "tests_failed": parsed["tests_failed"],
                "tests_skipped": parsed["tests_skipped"],
                "cases": parsed["cases"],
                "stdout": proc.stdout[-16000:],
                "stderr": proc.stderr[-16000:],
            }
        except subprocess.TimeoutExpired as exc:
            guest_test_ms = (time.monotonic() - t0) * 1000.0
            stdout = (exc.stdout or b"").decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = (exc.stderr or b"").decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return {
                "ok": False,
                "exit_code": 124,
                "file": rel_file,
                "error": f"Test timed out after {timeout_secs}s",
                "guest_test_ms": round(guest_test_ms, 3),
                "tests_passed": 0,
                "tests_failed": 1,
                "tests_skipped": 0,
                "cases": [],
                "stdout": stdout[-8000:],
                "stderr": stderr[-8000:],
            }


def make_handler(state: GuestDaemonState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send_json(200, {"ok": True, "synced_tree": state.synced_tree})
                return
            if self.path == "/manifest":
                self._send_json(200, state.manifest())
                return
            self._send_json(404, {"ok": False, "error": f"Unknown GET path: {self.path}"})

        def do_POST(self) -> None:
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/upload":
                try:
                    offset = int(urllib.parse.parse_qs(url.query)["offset"][0])
                    state.upload(offset, self.rfile.read(int(self.headers["Content-Length"])))
                    self._send_json(200, {"ok": True})
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                return

            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                return

            if self.path == "/sync":
                try:
                    self._send_json(200, state.sync(body))
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                return

            if self.path == "/run":
                if state.synced_tree is None:
                    self._send_json(409, {"ok": False, "error": "Guest has not been synced"})
                    return
                try:
                    res = state.run_test_file(body)
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                return

            if self.path == "/exec":
                cmd = body.get("command")
                if not cmd:
                    self._send_json(400, {"ok": False, "error": "Missing command"})
                    return
                cwd = str(body.get("cwd", state.repo_root))
                timeout = int(body.get("timeout_secs", 60))
                exec_env = state.base_test_env()
                for k, v in (body.get("env") or {}).items():
                    if str(k) != "VERS_API_KEY":
                        exec_env[str(k)] = str(v)
                t0 = time.monotonic()
                try:
                    proc = subprocess.run(
                        cmd if isinstance(cmd, list) else [_shell_bin(), "-c", str(cmd)],
                        cwd=cwd,
                        env=exec_env,
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                    )
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    self._send_json(400, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    return
                self._send_json(
                    200,
                    {
                        "ok": proc.returncode == 0,
                        "exit_code": proc.returncode,
                        "ms": round((time.monotonic() - t0) * 1000.0, 3),
                        "stdout": proc.stdout[-16000:],
                        "stderr": proc.stderr[-16000:],
                    },
                )
                return

            self._send_json(404, {"ok": False, "error": f"Unknown POST path: {self.path}"})

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description="vers-ci warm-RAM in-guest test daemon")
    ap.add_argument("--repo", default="/workspace/repo")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--state-file", default="/opt/vers-ci/state.json")
    args = ap.parse_args()

    state = GuestDaemonState(repo_root=args.repo, state_file=args.state_file)
    server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(state))
    print(f"[guest_daemon] listening on 0.0.0.0:{args.port}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
