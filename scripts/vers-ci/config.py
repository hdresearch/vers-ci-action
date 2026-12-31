#!/usr/bin/env python3
"""Declarative `vers-ci.toml` configuration loader using Python 3.11+ stdlib `tomllib`."""
from __future__ import annotations

import argparse
import dataclasses
import pathlib
import re
import tomllib
from typing import Any

from vmm_client import VmmError


DEFAULT_AUTO_CACHE_GLOBS = [
    "pyproject.toml",
    "requirements*.txt",
    "uv.lock",
    "poetry.lock",
    "package.json",
    "bun.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.lock",
    "go.sum",
    "Gemfile.lock",
]
VALID_PRESETS = ("generic",)
VALID_JUNIT_FORMATS = ("auto", "bun", "pytest", "generic")
VALID_TEMPLATE_FORMATS = ("erofs", "ext4")

_TOP_KEYS = {
    "project",
    "template",
    "image",
    "preset",
    "setup",
    "base",
    "pr",
    "test",
    "sandbox",
    "snapshots",
}
_TEMPLATE_KEYS = {
    "name",
    "image",
    "size_mib",
    "format",
    "force_rebuild",
    "ingest_timeout_secs",
}
_TEMPLATE_FORBIDDEN_CRED_KEYS = {"username", "password", "auth"}
_BASE_KEYS = {"cache_globs", "setup_cmd", "env"}
_PR_KEYS = {"prep_cmd", "prep_watch_globs", "env"}
_TEST_KEYS = {
    "pattern",
    "command",
    "concurrency",
    "timeout_secs",
    "test_timeout_ms",
    "junit_format",
    "suite_name",
}
_SANDBOX_KEYS = {"overlay_mb", "max_dirty_disk_mib", "guest_port", "prepare_timeout_secs"}
_SNAPSHOTS_KEYS = {"keep_base", "cleanup_pr"}


class ConfigError(VmmError):
    """Raised when `vers-ci.toml` cannot be found, parsed, or validated."""


@dataclasses.dataclass
class BaseConfig:
    cache_globs: list[str] = dataclasses.field(default_factory=list)
    setup_cmd: str | None = None
    env: dict[str, str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class PrConfig:
    prep_cmd: str | None = None
    prep_watch_globs: list[str] = dataclasses.field(default_factory=list)
    env: dict[str, str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class TestConfig:
    patterns: list[str] = dataclasses.field(default_factory=list)
    patterns_inferred: bool = False
    command: str | list[str] | None = None
    concurrency: int = 8
    timeout_secs: int = 120
    test_timeout_ms: int = 30_000
    junit_format: str = "auto"
    suite_name: str = "vers-ci-tests"


@dataclasses.dataclass
class SandboxConfig:
    overlay_mb: int | None = None
    max_dirty_disk_mib: int | None = None
    guest_port: int = 8080
    prepare_timeout_secs: int = 900


@dataclasses.dataclass
class SnapshotsConfig:
    keep_base: int = 3
    cleanup_pr: bool = True


@dataclasses.dataclass
class TemplateIngestConfig:
    name: str
    image: str
    size_mib: int | None = None
    format: str | None = None
    force_rebuild: bool = False
    ingest_timeout_secs: int = 600


@dataclasses.dataclass
class VersCiConfig:
    config_path: pathlib.Path | None = None
    from_file: bool = False
    project: str = "default"
    template: str | None = None
    template_ingest: TemplateIngestConfig | None = None
    preset: str = "generic"
    base: BaseConfig = dataclasses.field(default_factory=BaseConfig)
    pr: PrConfig = dataclasses.field(default_factory=PrConfig)
    test: TestConfig = dataclasses.field(default_factory=TestConfig)
    sandbox: SandboxConfig = dataclasses.field(default_factory=SandboxConfig)
    snapshots: SnapshotsConfig = dataclasses.field(default_factory=SnapshotsConfig)


def _sanitize_project_name(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw.strip()).strip("-")
    return cleaned or "default"


def _default_ingest_template_name(project: str) -> str:
    candidate = re.sub(r"[^A-Za-z0-9._-]+", "-", f"vers-ci-{project}").strip("-.")
    if not candidate or not candidate[0].isalnum():
        candidate = f"vers-ci-{candidate or 'default'}"
    return candidate[:64]


def _validate_ingest_template_name(name: str) -> str:
    if name == "default":
        raise ConfigError("template.name cannot be 'default' when ingesting an OCI image")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
        raise ConfigError(
            f"Invalid template name {name!r}; must match [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}"
        )
    return name


def _check_keys(section: str, data: dict[str, Any], allowed: set[str]) -> None:
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ConfigError(f"Unknown key(s) in {section}: {', '.join(unknown)}")


def _as_table(parent: dict[str, Any], key: str) -> dict[str, Any]:
    val = parent.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ConfigError(f"[{key}] must be a TOML table")
    return val


def _as_str(val: Any, field_name: str) -> str:
    if not isinstance(val, str):
        raise ConfigError(f"{field_name} must be a string")
    return val


def _as_opt_str(data: dict[str, Any], key: str, field_name: str) -> str | None:
    val = data.get(key)
    if val is None:
        return None
    s = _as_str(val, field_name).strip()
    return s if s else None


def _as_str_list(data: dict[str, Any], key: str, field_name: str, *, allow_scalar: bool = False) -> list[str]:
    val = data.get(key)
    if val is None:
        return []
    if allow_scalar and isinstance(val, str):
        return [val] if val.strip() else []
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ConfigError(f"{field_name} must be a list of strings")
    return [x for x in val if x]


def _as_pos_int(data: dict[str, Any], key: str, field_name: str, default: int | None = None) -> int | None:
    val = data.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise ConfigError(f"{field_name} must be a positive integer")
    return val


def _as_bool(data: dict[str, Any], key: str, field_name: str, default: bool) -> bool:
    val = data.get(key)
    if val is None:
        return default
    if not isinstance(val, bool):
        raise ConfigError(f"{field_name} must be a boolean")
    return val


def _as_env(data: dict[str, Any], key: str, field_name: str) -> dict[str, str]:
    val = data.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ConfigError(f"{field_name} must be a table of string key/value pairs")
    out: dict[str, str] = {}
    for k, v in val.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ConfigError(f"{field_name} entries must be strings")
        if k in ("VERS_API_KEY", "VERS_REGISTRY_PASSWORD"):
            raise ConfigError(f"{field_name} must not contain {k} (never send credentials to guests)")
        out[k] = v
    return out


def _as_command(data: dict[str, Any], key: str, field_name: str) -> str | list[str] | None:
    val = data.get(key)
    if val is None:
        return None
    if isinstance(val, str):
        return val.strip() or None
    if isinstance(val, list) and val and all(isinstance(x, str) for x in val):
        return list(val)
    raise ConfigError(f"{field_name} must be a non-empty string or list of strings")


def _infer_test_patterns(command: str | list[str] | None) -> list[str]:
    """Infer standard test discovery globs from a minimal `test = "..."` command."""
    if command is None:
        return []
    cmd_text = " ".join(command) if isinstance(command, list) else command
    low = cmd_text.lower()
    if "pytest" in low or "unittest" in low or "python" in low:
        return ["**/test_*.py", "**/*_test.py"]
    if "bun test" in low or "vitest" in low or "jest" in low:
        return [
            "**/*.test.ts",
            "**/*.test.tsx",
            "**/*.test.js",
            "**/*.test.jsx",
            "**/*.test.mts",
            "**/*.test.mjs",
            "**/*.test.cts",
            "**/*.test.cjs",
            "**/*.spec.ts",
            "**/*.spec.tsx",
            "**/*.spec.js",
            "**/*.spec.jsx",
            "**/*.spec.mts",
            "**/*.spec.mjs",
            "**/*.spec.cts",
            "**/*.spec.cjs",
            "**/*_test.ts",
            "**/*_test.tsx",
            "**/*_test.js",
            "**/*_test.jsx",
            "**/*_spec.ts",
            "**/*_spec.tsx",
            "**/*_spec.js",
            "**/*_spec.jsx",
        ]
    return []


def load_config(repo_dir: pathlib.Path, config_path: str | pathlib.Path | None = None) -> VersCiConfig:
    """Load `vers-ci.toml` if given or auto-discovered, else return generic defaults."""
    resolved_repo = repo_dir.resolve()
    chosen: pathlib.Path | None = None
    if config_path is not None and str(config_path).strip():
        chosen = pathlib.Path(config_path)
        if not chosen.is_file():
            raise ConfigError(f"Config file not found: {chosen}")
        chosen = chosen.resolve()
    else:
        candidate = resolved_repo / "vers-ci.toml"
        if candidate.is_file():
            chosen = candidate

    if chosen is None:
        project = _sanitize_project_name(resolved_repo.name)
        return VersCiConfig(
            config_path=None,
            from_file=False,
            project=project,
            template=None,
            preset="generic",
            test=TestConfig(suite_name=f"{project}-tests"),
        )

    try:
        raw = tomllib.loads(chosen.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse {chosen}: {exc}") from exc

    _check_keys("vers-ci.toml", raw, _TOP_KEYS)

    preset = _as_opt_str(raw, "preset", "preset") or "generic"
    if preset not in VALID_PRESETS:
        raise ConfigError(f"Invalid preset {preset!r}; expected one of: {', '.join(VALID_PRESETS)}")

    project_raw = _as_opt_str(raw, "project", "project")
    project = project_raw if project_raw is not None else _sanitize_project_name(resolved_repo.name)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", project):
        raise ConfigError(f"Invalid project name in config: {project!r}")

    top_image = _as_opt_str(raw, "image", "image")
    raw_template = raw.get("template")
    template: str | None = None
    template_ingest: TemplateIngestConfig | None = None

    if isinstance(raw_template, dict):
        cred_keys = sorted(set(raw_template.keys()) & _TEMPLATE_FORBIDDEN_CRED_KEYS)
        if cred_keys:
            raise ConfigError(
                f"[template] must not contain registry credentials ({', '.join(cred_keys)}); "
                "pass them via VERS_REGISTRY_USERNAME / VERS_REGISTRY_PASSWORD or action inputs"
            )
        _check_keys("[template]", raw_template, _TEMPLATE_KEYS)
        tbl_name = _as_opt_str(raw_template, "name", "template.name")
        tbl_image = _as_opt_str(raw_template, "image", "template.image")
        if top_image is not None and tbl_image is not None:
            raise ConfigError("Specify either top-level `image` or `[template].image`, not both")
        chosen_image = top_image if top_image is not None else tbl_image
        size_mib = _as_pos_int(raw_template, "size_mib", "template.size_mib", None)
        fmt = _as_opt_str(raw_template, "format", "template.format")
        if fmt is not None and fmt not in VALID_TEMPLATE_FORMATS:
            raise ConfigError(
                f"Invalid template.format {fmt!r}; expected one of: {', '.join(VALID_TEMPLATE_FORMATS)}"
            )
        force_rebuild = _as_bool(raw_template, "force_rebuild", "template.force_rebuild", False)
        ingest_timeout_secs = (
            _as_pos_int(raw_template, "ingest_timeout_secs", "template.ingest_timeout_secs", 600)
            or 600
        )
        if chosen_image is not None:
            resolved_name = _validate_ingest_template_name(
                tbl_name or _default_ingest_template_name(project)
            )
            template = resolved_name
            template_ingest = TemplateIngestConfig(
                name=resolved_name,
                image=chosen_image,
                size_mib=size_mib,
                format=fmt,
                force_rebuild=force_rebuild,
                ingest_timeout_secs=ingest_timeout_secs,
            )
        else:
            if size_mib is not None or fmt is not None or force_rebuild:
                raise ConfigError(
                    "[template].size_mib, format, and force_rebuild require `image` or `[template].image`"
                )
            template = tbl_name
    else:
        template = _as_opt_str(raw, "template", "template")
        if top_image is not None:
            resolved_name = _validate_ingest_template_name(
                template or _default_ingest_template_name(project)
            )
            template = resolved_name
            template_ingest = TemplateIngestConfig(name=resolved_name, image=top_image)

    base_tbl = _as_table(raw, "base")
    _check_keys("[base]", base_tbl, _BASE_KEYS)
    top_setup = _as_opt_str(raw, "setup", "setup")
    table_setup = _as_opt_str(base_tbl, "setup_cmd", "base.setup_cmd")
    if top_setup is not None and table_setup is not None:
        raise ConfigError("Specify either top-level `setup` or `[base].setup_cmd`, not both")
    setup_cmd = top_setup if top_setup is not None else table_setup
    cache_globs = _as_str_list(base_tbl, "cache_globs", "base.cache_globs")
    if not cache_globs and setup_cmd:
        cache_globs = list(DEFAULT_AUTO_CACHE_GLOBS)
    base_cfg = BaseConfig(
        cache_globs=cache_globs,
        setup_cmd=setup_cmd,
        env=_as_env(base_tbl, "env", "base.env"),
    )

    pr_tbl = _as_table(raw, "pr")
    _check_keys("[pr]", pr_tbl, _PR_KEYS)
    pr_cfg = PrConfig(
        prep_cmd=_as_opt_str(pr_tbl, "prep_cmd", "pr.prep_cmd"),
        prep_watch_globs=_as_str_list(pr_tbl, "prep_watch_globs", "pr.prep_watch_globs"),
        env=_as_env(pr_tbl, "env", "pr.env"),
    )

    raw_test = raw.get("test")
    if isinstance(raw_test, (str, list)):
        test_tbl: dict[str, Any] = {"command": raw_test}
    else:
        test_tbl = _as_table(raw, "test")
    _check_keys("[test]", test_tbl, _TEST_KEYS)
    test_command = _as_command(test_tbl, "command", "test.command")
    patterns = _as_str_list(test_tbl, "pattern", "test.pattern", allow_scalar=True)
    patterns_inferred = False
    if not patterns:
        patterns = _infer_test_patterns(test_command)
        patterns_inferred = bool(patterns)

    junit_format = _as_opt_str(test_tbl, "junit_format", "test.junit_format") or "auto"
    if junit_format not in VALID_JUNIT_FORMATS:
        raise ConfigError(
            f"Invalid test.junit_format {junit_format!r}; expected one of: {', '.join(VALID_JUNIT_FORMATS)}"
        )

    test_cfg = TestConfig(
        patterns=patterns,
        patterns_inferred=patterns_inferred,
        command=test_command,
        concurrency=_as_pos_int(test_tbl, "concurrency", "test.concurrency", 8) or 8,
        timeout_secs=_as_pos_int(test_tbl, "timeout_secs", "test.timeout_secs", 120) or 120,
        test_timeout_ms=_as_pos_int(test_tbl, "test_timeout_ms", "test.test_timeout_ms", 30_000) or 30_000,
        junit_format=junit_format,
        suite_name=_as_opt_str(test_tbl, "suite_name", "test.suite_name") or f"{project}-tests",
    )

    sbx_tbl = _as_table(raw, "sandbox")
    if "ram_mib" in sbx_tbl:
        raise ConfigError(
            "sandbox.ram_mib is not supported by vers-vmm POST /v1/sandboxes; "
            "configure guest RAM on the host with --ram-mib"
        )
    _check_keys("[sandbox]", sbx_tbl, _SANDBOX_KEYS)
    sandbox_cfg = SandboxConfig(
        overlay_mb=_as_pos_int(sbx_tbl, "overlay_mb", "sandbox.overlay_mb", None),
        max_dirty_disk_mib=_as_pos_int(sbx_tbl, "max_dirty_disk_mib", "sandbox.max_dirty_disk_mib", None),
        guest_port=_as_pos_int(sbx_tbl, "guest_port", "sandbox.guest_port", 8080) or 8080,
        prepare_timeout_secs=_as_pos_int(sbx_tbl, "prepare_timeout_secs", "sandbox.prepare_timeout_secs", 900)
        or 900,
    )

    snaps_tbl = _as_table(raw, "snapshots")
    _check_keys("[snapshots]", snaps_tbl, _SNAPSHOTS_KEYS)
    snapshots_cfg = SnapshotsConfig(
        keep_base=_as_pos_int(snaps_tbl, "keep_base", "snapshots.keep_base", 3) or 3,
        cleanup_pr=_as_bool(snaps_tbl, "cleanup_pr", "snapshots.cleanup_pr", True),
    )

    return VersCiConfig(
        config_path=chosen,
        from_file=True,
        project=project,
        template=template,
        template_ingest=template_ingest,
        preset=preset,
        base=base_cfg,
        pr=pr_cfg,
        test=test_cfg,
        sandbox=sandbox_cfg,
        snapshots=snapshots_cfg,
    )


def apply_cli_overrides(cfg: VersCiConfig, args: argparse.Namespace) -> VersCiConfig:
    """Apply explicitly supplied CLI flags on top of `cfg` (CLI always wins over `vers-ci.toml`)."""
    out = dataclasses.replace(
        cfg,
        template_ingest=(
            dataclasses.replace(cfg.template_ingest) if cfg.template_ingest is not None else None
        ),
        base=dataclasses.replace(cfg.base, cache_globs=list(cfg.base.cache_globs), env=dict(cfg.base.env)),
        pr=dataclasses.replace(
            cfg.pr, prep_watch_globs=list(cfg.pr.prep_watch_globs), env=dict(cfg.pr.env)
        ),
        test=dataclasses.replace(cfg.test, patterns=list(cfg.test.patterns)),
        sandbox=dataclasses.replace(cfg.sandbox),
        snapshots=dataclasses.replace(cfg.snapshots),
    )

    if getattr(args, "project", None) is not None:
        out.project = args.project
    if getattr(args, "template", None) is not None:
        out.template = args.template
        if out.template_ingest is not None:
            out.template_ingest.name = _validate_ingest_template_name(args.template)

    cli_image = getattr(args, "image", None)
    if cli_image is not None and cli_image.strip():
        resolved_name = _validate_ingest_template_name(
            out.template or _default_ingest_template_name(out.project)
        )
        out.template = resolved_name
        if out.template_ingest is None:
            out.template_ingest = TemplateIngestConfig(name=resolved_name, image=cli_image.strip())
        else:
            out.template_ingest.name = resolved_name
            out.template_ingest.image = cli_image.strip()

    if getattr(args, "template_size_mib", None) is not None:
        if args.template_size_mib < 1:
            raise ConfigError("--template-size-mib must be >= 1")
        if out.template_ingest is None:
            raise ConfigError("--template-size-mib requires `image` / `--image`")
        out.template_ingest.size_mib = args.template_size_mib
    if getattr(args, "template_format", None) is not None:
        if args.template_format not in VALID_TEMPLATE_FORMATS:
            raise ConfigError(f"Invalid --template-format {args.template_format!r}")
        if out.template_ingest is None:
            raise ConfigError("--template-format requires `image` / `--image`")
        out.template_ingest.format = args.template_format
    if getattr(args, "force_rebuild_template", False):
        if out.template_ingest is None:
            raise ConfigError("--force-rebuild-template requires `image` / `--image`")
        out.template_ingest.force_rebuild = True

    if getattr(args, "setup_cmd", None) is not None:
        out.base.setup_cmd = args.setup_cmd
        if not out.base.cache_globs:
            out.base.cache_globs = list(DEFAULT_AUTO_CACHE_GLOBS)
    if getattr(args, "cache_glob", None):
        out.base.cache_globs = list(args.cache_glob)

    if getattr(args, "prep_cmd", None) is not None:
        out.pr.prep_cmd = args.prep_cmd

    if getattr(args, "pattern", None):
        out.test.patterns = list(args.pattern)
        out.test.patterns_inferred = False
    if getattr(args, "test_command", None) is not None:
        out.test.command = args.test_command
        if not out.test.patterns:
            out.test.patterns = _infer_test_patterns(out.test.command)
            out.test.patterns_inferred = bool(out.test.patterns)
    if getattr(args, "concurrency", None) is not None:
        if args.concurrency < 1:
            raise ConfigError("--concurrency must be >= 1")
        out.test.concurrency = args.concurrency
    if getattr(args, "vm_timeout_secs", None) is not None:
        if args.vm_timeout_secs < 1:
            raise ConfigError("--vm-timeout-secs must be >= 1")
        out.test.timeout_secs = args.vm_timeout_secs
    if getattr(args, "test_timeout_ms", None) is not None:
        if args.test_timeout_ms < 1:
            raise ConfigError("--test-timeout-ms must be >= 1")
        out.test.test_timeout_ms = args.test_timeout_ms
    if getattr(args, "junit_format", None) is not None:
        if args.junit_format not in VALID_JUNIT_FORMATS:
            raise ConfigError(f"Invalid --junit-format {args.junit_format!r}")
        out.test.junit_format = args.junit_format
    if getattr(args, "suite_name", None) is not None:
        out.test.suite_name = args.suite_name

    if getattr(args, "overlay_mb", None) is not None:
        if args.overlay_mb < 1:
            raise ConfigError("--overlay-mb must be >= 1")
        out.sandbox.overlay_mb = args.overlay_mb
    if getattr(args, "max_dirty_disk_mib", None) is not None:
        if args.max_dirty_disk_mib < 1:
            raise ConfigError("--max-dirty-disk-mib must be >= 1")
        out.sandbox.max_dirty_disk_mib = args.max_dirty_disk_mib
    if getattr(args, "guest_port", None) is not None:
        out.sandbox.guest_port = args.guest_port
    if getattr(args, "prepare_timeout_secs", None) is not None:
        out.sandbox.prepare_timeout_secs = args.prepare_timeout_secs

    if getattr(args, "keep_base", None) is not None:
        if args.keep_base < 1:
            raise ConfigError("--keep-base must be >= 1")
        out.snapshots.keep_base = args.keep_base
    if getattr(args, "keep_pr_snapshot", False):
        out.snapshots.cleanup_pr = False

    return out
