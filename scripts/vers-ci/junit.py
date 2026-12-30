#!/usr/bin/env python3
"""JUnit XML emitter and CI summary formatter for vers-ci."""
from __future__ import annotations

import math
import pathlib
import re
import statistics
import xml.etree.ElementTree as ET
from typing import Any


_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f]")


def _sanitize_xml(text: str) -> str:
    return _ILLEGAL_XML_RE.sub("", text)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return ordered[int(k)]
    return ordered[f] * (c - k) + ordered[c] * (k - f)


def summarize_latencies(values: list[float]) -> dict[str, float]:
    if not values:
        return {"mean": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0, "min": 0.0}
    return {
        "mean": round(statistics.mean(values), 3),
        "p50": round(percentile(values, 50.0), 3),
        "p95": round(percentile(values, 95.0), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


_STRIP_EXT_RE = re.compile(r"\.(?:tsx?|jsx?|py|go|rb|rs)$")


def _classname_for_file(file_path: str) -> str:
    return _STRIP_EXT_RE.sub("", file_path).replace("/", ".")


def write_junit_xml(
    output_path: pathlib.Path,
    suite_name: str,
    results: list[dict[str, Any]],
    total_wall_s: float,
) -> None:
    """Write standard JUnit XML compatible with GitHub Actions test reporters."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    total_cases = 0
    total_failures = 0
    total_errors = 0
    total_skipped = 0

    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", name=suite_name)

    for item in results:
        file_path = str(item.get("file", "unknown"))
        classname = _classname_for_file(file_path)
        cases = item.get("cases") or []
        stdout = _sanitize_xml(str(item.get("stdout", "")))
        stderr = _sanitize_xml(str(item.get("stderr", "")))
        infra_error = item.get("error")

        if cases:
            for case in cases:
                total_cases += 1
                status = case.get("status", "pass")
                dur_s = float(case.get("duration_ms", 0.0)) / 1000.0
                tc = ET.SubElement(
                    suite,
                    "testcase",
                    classname=classname,
                    name=_sanitize_xml(str(case.get("name", file_path))),
                    time=f"{dur_s:.4f}",
                )
                if status == "fail":
                    total_failures += 1
                    fail_el = ET.SubElement(
                        tc,
                        "failure",
                        message=_sanitize_xml(str(case.get("message") or f"Test failed in {file_path}")),
                        type="AssertionError",
                    )
                    detail = case.get("detail") or stderr or stdout
                    fail_el.text = _sanitize_xml(str(detail)[-16000:])
                elif status == "error":
                    total_errors += 1
                    err_el = ET.SubElement(
                        tc,
                        "error",
                        message=_sanitize_xml(str(case.get("message") or f"Test error in {file_path}")),
                    )
                    detail = case.get("detail") or stderr or stdout
                    err_el.text = _sanitize_xml(str(detail)[-16000:])
                elif status == "skip":
                    total_skipped += 1
                    ET.SubElement(tc, "skipped")
            # If the file exited non-zero even though no individual case was parsed as failed,
            # emit a synthetic error case so JUnit never reports green on a failed exit code.
            if not item.get("ok") and not any(c.get("status") in ("fail", "error") for c in cases):
                total_cases += 1
                total_errors += 1
                dur_s = float(item.get("guest_test_ms", 0.0)) / 1000.0
                tc = ET.SubElement(
                    suite,
                    "testcase",
                    classname=classname,
                    name=f"{file_path} (process exit {item.get('exit_code')})",
                    time=f"{dur_s:.4f}",
                )
                err_el = ET.SubElement(
                    tc,
                    "error",
                    message=_sanitize_xml(
                        str(infra_error or f"Process exited with code {item.get('exit_code')}")
                    ),
                )
                err_el.text = _sanitize_xml((stderr + "\n" + stdout)[-16000:])
        else:
            passed_n = int(item.get("tests_passed", 0))
            skipped_n = int(item.get("tests_skipped", 0))
            failed_n = int(item.get("tests_failed", 0))
            # Never fabricate a passing JUnit testcase when a file ran 0 tests.
            if item.get("ok") and not infra_error and passed_n == 0 and failed_n == 0 and skipped_n == 0:
                continue
            total_cases += 1
            dur_s = float(item.get("guest_test_ms", item.get("e2e_vm_ms", 0.0))) / 1000.0
            tc = ET.SubElement(
                suite,
                "testcase",
                classname=classname,
                name=file_path,
                time=f"{dur_s:.4f}",
            )
            if infra_error:
                total_errors += 1
                err_el = ET.SubElement(tc, "error", message=_sanitize_xml(str(infra_error)))
                err_el.text = _sanitize_xml((stderr + "\n" + stdout)[-16000:])
            elif not item.get("ok"):
                total_failures += 1
                fail_el = ET.SubElement(
                    tc,
                    "failure",
                    message=_sanitize_xml(
                        f"{file_path} failed (exit code {item.get('exit_code')})"
                    ),
                )
                fail_el.text = _sanitize_xml((stderr + "\n" + stdout)[-16000:])
            elif passed_n == 0 and skipped_n > 0:
                total_skipped += 1
                ET.SubElement(tc, "skipped")
            if stdout:
                so = ET.SubElement(tc, "system-out")
                so.text = stdout[-8000:]
            if stderr:
                se = ET.SubElement(tc, "system-err")
                se.text = stderr[-8000:]

    suite.set("tests", str(total_cases))
    suite.set("failures", str(total_failures))
    suite.set("errors", str(total_errors))
    suite.set("skipped", str(total_skipped))
    suite.set("time", f"{total_wall_s:.3f}")

    root.set("tests", str(total_cases))
    root.set("failures", str(total_failures))
    root.set("errors", str(total_errors))
    root.set("skipped", str(total_skipped))
    root.set("time", f"{total_wall_s:.3f}")

    ET.indent(root, space="  ")
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    output_path.write_bytes(xml_bytes + b"\n")


def format_markdown_summary(report: dict[str, Any]) -> str:
    """Format a concise GitHub Actions / terminal Markdown summary."""
    s = report["summary"]
    lat = report["latency_ms"]
    pr = report.get("pr_snapshot") or {}
    title = report.get("summary_title") or "vers-ci DB Test Summary"
    lines = [
        f"## {title} ({'PASS' if s['all_passed'] else 'FAIL'})",
        "",
        f"- **Files:** {s['files_passed']}/{s['files_total']} passed ({s['files_failed']} failed, {s['files_errored']} infra errors)",
        f"- **Tests:** {s['tests_passed']} passed, {s['tests_failed']} failed, {s['tests_skipped']} skipped",
        f"- **Concurrency:** `{s['concurrency']}` (1 file / isolated KVM micro-VM)",
        f"- **Wall time:** `{s['fanout_wall_s']:.2f}s` (`{s['vms_per_sec']:.2f} VMs/s`)",
    ]
    if pr.get("snapshot_id"):
        lines.append(
            f"- **PR snapshot:** `{pr['snapshot_id']}` "
            f"(from `{pr.get('base_snapshot_id') or 'rootfs'}`, sync `{pr.get('sync_ms', 0):.1f} ms`, "
            f"snapshot API `{pr.get('snapshot_api_ms', 0):.1f} ms`, "
            f"VMM sleep `{(pr.get('sleep_us') or 0) / 1000.0:.2f} ms`, "
            f"RAM delta `{(pr.get('ram_kib') or 0) / 1024.0:.1f} MiB`)"
        )
    lines.extend(
        [
            "",
            "| Metric | Mean (ms) | p50 (ms) | p95 (ms) | Max (ms) |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for key, label in [
        ("resume_api", "Resume API"),
        ("vmm_clone", "VMM clone/wake"),
        ("guest_test", "Guest test exec"),
        ("delete_api", "Delete API"),
        ("e2e_vm", "End-to-end / VM"),
    ]:
        m = lat.get(key, {})
        lines.append(
            f"| {label} | {m.get('mean', 0):.2f} | {m.get('p50', 0):.2f} | "
            f"{m.get('p95', 0):.2f} | {m.get('max', 0):.2f} |"
        )

    failures = [r for r in report.get("results", []) if not r.get("ok")]
    if failures:
        lines.extend(["", "### Failures", ""])
        for f in failures[:20]:
            msg = f.get("error") or f"exit {f.get('exit_code')}"
            lines.append(f"- `{f['file']}` ({msg}, `{f.get('guest_test_ms', 0):.0f} ms`)")
    return "\n".join(lines) + "\n"
