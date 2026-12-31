#!/usr/bin/env python3
"""vers-ci — Warm-RAM 1-file-per-VM CI test runner powered by vers-vmm / Burst.

Workflow:
  1. `vers_ci.py build-base` (on `main`): boots a sandbox on your Burst template, syncs the
     checkout, runs `base.setup_cmd` (and `pr.prep_cmd` if configured), captures a cache-keyed
     warm-RAM snapshot `vers-ci-base-<project>-<cache_key>`, and prunes old bases beyond
     `snapshots.keep_base`.
  2. `vers_ci.py run` (on every PR): resumes the exact matching base snapshot (or starts cleanly
     from the template when lockfiles, setup, or template changed), syncs PR files, runs
     `pr.prep_cmd` if needed, takes a chained PR snapshot, fans out every test file
     1-file-per-isolated-KVM-VM in parallel, and emits JUnit XML + JSON latency metrics.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import fnmatch
import hashlib
import json
import os
import pathlib
import re
import sys
import time
import zlib
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from config import ConfigError, TemplateIngestConfig, VersCiConfig, apply_cli_overrides, load_config
from junit import format_markdown_summary, summarize_latencies, write_junit_xml
from repo_tree import Tree, checkout_tree, select, tree_digest, write_bundle
from vmm_client import VmmClient, VmmError


# vers-vmm rejects request bodies over 1 MiB.
UPLOAD_CHUNK_BYTES = 1_000_000

# Files injected into generic sandboxes; hashed into base cache keys so action updates roll bases.
GUEST_DAEMON_FILES = ("guest_daemon.py", "repo_tree.py")

# Bootstrapper that launches guest_daemon.py on any stock Burst template (no custom rootfs needed).
_GENERIC_DAEMON_BOOTSTRAP = (
    "import base64,json,os,pathlib,sys,zlib;"
    "d=pathlib.Path('/tmp/vers-ci-daemon');d.mkdir(parents=True,exist_ok=True);"
    "pathlib.Path('/workspace/repo').mkdir(parents=True,exist_ok=True);"
    "files=json.loads(zlib.decompress(base64.b64decode(sys.argv[1])).decode('utf-8'));"
    "[d.joinpath(k).write_text(v,encoding='utf-8') for k,v in files.items()];"
    "os.execv(sys.executable,[sys.executable,str(d/'guest_daemon.py'),"
    "'--port',sys.argv[2],'--repo','/workspace/repo',"
    "'--state-file','/opt/vers-ci/state.json'])"
)


def daemon_digest() -> str:
    """Hash the guest daemon files injected into sandboxes so updates invalidate old bases."""
    hasher = hashlib.sha256()
    for name in GUEST_DAEMON_FILES:
        hasher.update(name.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(hashlib.sha256((SCRIPT_DIR / name).read_bytes()).digest())
    return hasher.hexdigest()


def build_generic_daemon_command(guest_port: int) -> list[str]:
    """Build a self-bootstrapping command that runs `guest_daemon.py` on any stock Python template."""
    files = {
        name: (SCRIPT_DIR / name).read_text(encoding="utf-8")
        for name in GUEST_DAEMON_FILES
    }
    raw = json.dumps(files, separators=(",", ":")).encode("utf-8")
    encoded = base64.b64encode(zlib.compress(raw, level=9)).decode("ascii")
    return ["python3", "-c", _GENERIC_DAEMON_BOOTSTRAP, encoded, str(guest_port)]


def compute_cache_key(
    tree: Tree,
    cache_globs: list[str] | None = None,
    *,
    template: str | None = None,
    template_image: str | None = None,
    template_digest: str | None = None,
    setup_cmd: str | None = None,
    setup_env: dict[str, str] | None = None,
    prep_cmd: str | None = None,
    prep_env: dict[str, str] | None = None,
    prep_watch_globs: list[str] | None = None,
    extra_salt: str = "",
) -> dict[str, Any]:
    """Compute base snapshot cache key from daemon code, template, setup, and watched inputs.

    When `prep_cmd` is paired with `prep_watch_globs`, `build-base` bakes `prep_cmd` into the
    base snapshot and hashes `prep_cmd`, `prep_env`, and the matched watched files into this
    key so edits or deletions to watched files start clean instead of running on stale output.
    When `prep_cmd` has no `prep_watch_globs`, `build-base` leaves `prep_cmd` unrun so each PR
    runs it once on clean pre-prep state.
    """
    matched_cache = select(tree, cache_globs or [])
    bake_prep = bool(prep_cmd and prep_watch_globs)
    matched_prep = select(tree, prep_watch_globs or []) if bake_prep else {}
    components: list[Any] = [
        extra_salt,
        "generic",
        daemon_digest(),
        template or "",
        setup_cmd or "",
        sorted((setup_env or {}).items()),
        tree_digest(matched_cache),
        prep_cmd if bake_prep else "",
        sorted((prep_env or {}).items()) if bake_prep else [],
        tree_digest(matched_prep) if bake_prep else "",
    ]
    if template_image:
        components.extend([template_image, template_digest or ""])
    digest = hashlib.sha256(json.dumps(components).encode()).hexdigest()
    return {
        "cache_key": digest[:16],
        "sha256": digest,
        "files_hashed": len(matched_cache.keys() | matched_prep.keys()),
    }


def _resolve_config(args: argparse.Namespace) -> VersCiConfig:
    repo_dir = pathlib.Path(args.repo).resolve()
    cfg = load_config(repo_dir, getattr(args, "config", None))
    return apply_cli_overrides(cfg, args)


def _cache_key_from_args(
    args: argparse.Namespace,
    tree: Tree,
    cfg: VersCiConfig,
    *,
    template_digest: str | None = None,
) -> dict[str, Any]:
    return compute_cache_key(
        tree,
        cfg.base.cache_globs,
        template=cfg.template,
        template_image=cfg.template_ingest.image if cfg.template_ingest else None,
        template_digest=template_digest,
        setup_cmd=cfg.base.setup_cmd,
        setup_env=cfg.base.env,
        prep_cmd=cfg.pr.prep_cmd,
        prep_env=cfg.pr.env,
        prep_watch_globs=cfg.pr.prep_watch_globs,
        extra_salt=args.salt,
    )


def ensure_template_ready(
    client: VmmClient,
    ingest_cfg: TemplateIngestConfig,
    *,
    registry_username: str | None = None,
    registry_password: str | None = None,
    stage: str = "base",
) -> dict[str, Any]:
    """Ensure an OCI-backed Burst template is ingested and ready before booting sandboxes."""
    if stage != "base" and not ingest_cfg.force_rebuild:
        try:
            existing = client.get_template(ingest_cfg.name)
            if (
                existing.get("status") == "ready"
                and existing.get("image") == ingest_cfg.image
            ):
                print(
                    f"[template] Using ready template {ingest_cfg.name!r} "
                    f"(image={ingest_cfg.image}, digest={existing.get('manifest_digest') or 'n/a'})",
                    flush=True,
                )
                return existing
        except VmmError as exc:
            if exc.status != 404:
                raise

    t0 = time.monotonic()
    print(
        f"[template] Ensuring OCI template {ingest_cfg.name!r} from {ingest_cfg.image}...",
        flush=True,
    )
    rec = client.ingest_template(
        name=ingest_cfg.name,
        image=ingest_cfg.image,
        size_mib=ingest_cfg.size_mib,
        fmt=ingest_cfg.format,
        force_rebuild=ingest_cfg.force_rebuild,
        username=registry_username or None,
        password=registry_password or None,
    )
    status = str(rec.get("status") or "").lower()
    if status == "ready":
        print(
            f"[template] Template {ingest_cfg.name!r} ready "
            f"(digest={rec.get('manifest_digest') or 'n/a'})",
            flush=True,
        )
        return rec
    if status == "failed":
        raise VmmError(
            f"Template {ingest_cfg.name!r} ingestion failed: {rec.get('error') or 'unknown error'}"
        )

    deadline = t0 + float(ingest_cfg.ingest_timeout_secs)
    poll_interval = 1.0
    while True:
        if time.monotonic() >= deadline:
            raise VmmError(
                f"Template {ingest_cfg.name!r} did not finish ingesting within "
                f"{ingest_cfg.ingest_timeout_secs}s (last status={status!r})"
            )
        time.sleep(poll_interval)
        poll_interval = min(poll_interval * 1.5, 5.0)
        rec = client.get_template(ingest_cfg.name)
        status = str(rec.get("status") or "").lower()
        if status == "ready":
            elapsed = time.monotonic() - t0
            print(
                f"[template] Template {ingest_cfg.name!r} ingested in {elapsed:.1f}s "
                f"(digest={rec.get('manifest_digest') or 'n/a'})",
                flush=True,
            )
            return rec
        if status == "failed":
            raise VmmError(
                f"Template {ingest_cfg.name!r} ingestion failed: {rec.get('error') or 'unknown error'}"
            )


def fetch_capabilities_or_fallback(client: VmmClient) -> tuple[dict[str, Any], bool]:
    """Query `GET /v1/capabilities`, falling back to `/v1/templates` + `/healthz` on older servers."""
    try:
        return client.capabilities(), False
    except VmmError as exc:
        if exc.status not in (404, 405, 501):
            raise

    templates: list[dict[str, Any]] = []
    try:
        templates = client.list_templates()
    except VmmError:
        pass

    hz: dict[str, Any] = {}
    try:
        hz = client.healthz()
    except VmmError:
        pass

    compute: dict[str, Any] | None = None
    if any(k in hz for k in ("ram_mib", "vcpus", "overlay_mb", "max_dirty_disk_mib")):
        overlay_mb = hz.get("overlay_mb")
        compute = {
            "ram_mib": hz.get("ram_mib"),
            "vcpus": hz.get("vcpus"),
            "min_overlay_mb": min(16, overlay_mb) if isinstance(overlay_mb, int) else None,
            "max_overlay_mb": overlay_mb,
            "max_dirty_disk_mib": hz.get("max_dirty_disk_mib"),
            "max_session_ram_mib": hz.get("max_session_ram_mib"),
            "max_tenant_snapshot_ram_mib": hz.get("max_tenant_snapshot_ram_mib"),
            "max_tenant_sandboxes": None,
            "max_tenant_snapshots": None,
        }
    return {
        "ok": True,
        "compute": compute,
        "rate_limits": None,
        "templates": {
            "oci_ingest_enabled": None,
            "available": templates,
        },
    }, True


def sync_guest(
    client: VmmClient,
    port_url: str,
    repo_dir: pathlib.Path,
    tree: Tree,
    *,
    cfg: VersCiConfig,
    stage: str = "base",
    from_rootfs: bool = False,
) -> dict[str, Any]:
    """Make the guest's repository and prepared state match the checkout."""

    def call(method: str, path: str, body: Any = None, timeout: float = 60.0) -> dict[str, Any]:
        status, resp = client.guest_request_json(port_url, method, path, body, timeout=timeout)
        if status != 200:
            error = resp.get("error") if isinstance(resp, dict) else None
            raise VmmError(f"Guest {path} failed (HTTP {status}): {error or resp}", status=status)
        return resp

    guest = call("GET", "/manifest")
    guest_tree: Tree = guest["tree"]
    upload = [p for p, entry in tree.items() if guest_tree.get(p) != entry]
    deleted = [p for p in guest_tree if p not in tree]

    keys: dict[str, str] = {}
    if cfg.base.cache_globs:
        keys["cache"] = tree_digest(select(tree, cfg.base.cache_globs))
    if cfg.base.setup_cmd:
        keys["setup"] = hashlib.sha256(
            json.dumps([cfg.base.setup_cmd, sorted(cfg.base.env.items())]).encode()
        ).hexdigest()

    guest_keys = guest.get("keys") or {}
    cache_changed = bool(cfg.base.cache_globs) and (guest_keys.get("cache") != keys.get("cache"))
    setup_changed = bool(cfg.base.setup_cmd) and (guest_keys.get("setup") != keys.get("setup"))
    run_setup = bool(
        cfg.base.setup_cmd and (stage == "base" or from_rootfs or cache_changed or setup_changed)
    )

    run_prep = False
    if cfg.pr.prep_cmd:
        if cfg.pr.prep_watch_globs:
            prep_inputs = select(tree, cfg.pr.prep_watch_globs)
            prep_key = hashlib.sha256(
                json.dumps(
                    [cfg.pr.prep_cmd, sorted(cfg.pr.env.items()), tree_digest(prep_inputs)]
                ).encode()
            ).hexdigest()
            keys["prep"] = prep_key
            if stage == "base" or from_rootfs or guest_keys.get("prep") != prep_key:
                run_prep = True
            else:
                changed = dict.fromkeys(upload + deleted, "")
                run_prep = bool(select(changed, cfg.pr.prep_watch_globs))
        elif stage != "base":
            # Without prep_watch_globs, build-base leaves prep_cmd unrun so every PR
            # runs prep_cmd once on clean pre-prep state rather than stale prior output.
            run_prep = True

    steps: list[str] = []
    if run_setup:
        steps.append("setup")
    if run_prep:
        steps.append("prep")

    sync_body: dict[str, Any] = {
        "tree_digest": tree_digest(tree),
        "keys": keys,
        "steps": steps,
    }
    if run_setup:
        sync_body["setup_cmd"] = cfg.base.setup_cmd
        if cfg.base.env:
            sync_body["setup_env"] = cfg.base.env
    if run_prep:
        sync_body["prep_cmd"] = cfg.pr.prep_cmd
        if cfg.pr.env:
            sync_body["prep_env"] = cfg.pr.env

    changes = json.dumps({"deleted": deleted, "paths": list(tree)}).encode()
    payload = changes + (write_bundle(repo_dir, upload) if upload else b"")
    for offset in range(0, len(payload), UPLOAD_CHUNK_BYTES):
        call("POST", f"/upload?offset={offset}", payload[offset : offset + UPLOAD_CHUNK_BYTES])
    sync_body["changes_bytes"] = len(changes)
    resp = call("POST", "/sync", sync_body, timeout=590.0)
    return {
        "files_uploaded": len(upload),
        "files_deleted": len(deleted),
        "upload_bytes": len(payload),
        "steps": steps,
        "timings_ms": resp["timings_ms"],
    }


def discover_test_files(
    repo_dir: pathlib.Path,
    *,
    patterns: list[str],
    tree: Tree | None = None,
    explicit_files: list[str] | None = None,
    file_list_path: pathlib.Path | None = None,
    offset: int = 0,
    max_files: int | None = None,
) -> list[str]:
    """Discover sorted repo-relative test file paths matching globs or explicit lists.

    Matches against the git checkout tree (`tree` or `checkout_tree(repo_dir)`) when available
    so git-ignored directories like `.venv/` or `node_modules/` are never collected and `**/`
    globs match at the repository root as well as nested subdirectories.
    """
    found: set[str] = set()
    if explicit_files:
        for f in explicit_files:
            rel = f.strip().lstrip("./")
            if rel:
                found.add(rel)
    if file_list_path:
        for line in file_list_path.read_text(encoding="utf-8").splitlines():
            rel = line.strip().lstrip("./")
            if rel and not rel.startswith("#"):
                found.add(rel)
    if not explicit_files and not file_list_path:
        active_tree = tree
        if active_tree is None:
            try:
                active_tree = checkout_tree(repo_dir)
            except Exception:
                active_tree = None
        if active_tree is not None:
            for rel in select(active_tree, patterns):
                if (repo_dir / rel).is_file():
                    found.add(rel)
        else:
            for pat in patterns:
                for p in repo_dir.glob(pat):
                    if p.is_file():
                        found.add(p.relative_to(repo_dir).as_posix())

    ordered = sorted(found)
    if offset > 0:
        ordered = ordered[offset:]
    if max_files is not None:
        ordered = ordered[:max_files]
    return ordered


def _delete_quietly(kind: str, fn: Any, item_id: str) -> None:
    try:
        fn(item_id)
    except Exception as exc:
        print(f"[vers-ci] Warning: could not delete {kind} {item_id}: {exc}", file=sys.stderr, flush=True)


def _base_prefix(project: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", project):
        raise ValueError(f"Invalid --project name: {project!r}")
    return f"vers-ci-base-{project}-"


def snapshot_synced_guest(
    client: VmmClient,
    args: argparse.Namespace,
    tree: Tree,
    *,
    cfg: VersCiConfig,
    name: str,
    base_snapshot: str | None,
    tags: dict[str, str],
    stage: str = "base",
    require_base: bool = False,
) -> dict[str, Any]:
    """Start a sandbox from `base_snapshot` or template, sync it to the checkout, and snapshot it."""
    t_start = time.monotonic()
    guest_port = cfg.sandbox.guest_port

    def start(**source: Any) -> dict[str, Any]:
        return client.create_sandbox(
            name=f"{name}-stage",
            ports=[guest_port],
            network=True,
            timeout_secs=cfg.sandbox.prepare_timeout_secs,
            max_dirty_disk_mib=cfg.sandbox.max_dirty_disk_mib,
            tags=tags,
            **source,
        )

    sbx: dict[str, Any] | None = None
    if base_snapshot:
        try:
            sbx = start(snapshot=base_snapshot)
        except VmmError as exc:
            if exc.status not in (404, 409) or require_base:
                raise
            print(f"[vers-ci] Can't resume base snapshot, starting clean from template: {exc}", flush=True)
            base_snapshot = None
    from_rootfs = sbx is None
    if sbx is None:
        sbx = start(
            template=cfg.template,
            overlay_mb=cfg.sandbox.overlay_mb,
            command=build_generic_daemon_command(guest_port),
        )
    start_ms = (time.monotonic() - t_start) * 1000.0
    try:
        port_url = client.sandbox_port_url(sbx, guest_port)
        try:
            client.wait_for_guest(port_url, timeout=60.0)
        except VmmError as exc:
            logs = (client.get_sandbox(sbx["id"]).get("logs") or "")[-4000:]
            raise VmmError(f"{exc}\nSandbox logs:\n{logs}") from exc
        t_sync = time.monotonic()
        sync = sync_guest(
            client,
            port_url,
            pathlib.Path(args.repo).resolve(),
            tree,
            cfg=cfg,
            stage=stage,
            from_rootfs=from_rootfs,
        )
        sync_ms = (time.monotonic() - t_sync) * 1000.0
        t_snap = time.monotonic()
        snap = client.snapshot_sandbox(sbx["id"], name=name, stop=True, timeout=180.0)
        snap_ms = (time.monotonic() - t_snap) * 1000.0
    except BaseException:
        _delete_quietly("sandbox", client.delete_sandbox, sbx["id"])
        raise

    result = {
        "snapshot_id": snap["id"],
        "snapshot_name": name,
        "base_snapshot_id": base_snapshot,
        "start_ms": round(start_ms, 2),
        "sync_ms": round(sync_ms, 2),
        "sync": sync,
        "snapshot_api_ms": round(snap_ms, 2),
        "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
        **{
            k: snap.get(k)
            for k in ("sleep_us", "ram_kib", "disk_kib", "ram_backed", "ram_backing_status", "ram_backing_bytes")
        },
    }
    print(
        f"[vers-ci] Snapshot {snap['id']} (name={name}) ready in {result['total_ms'] / 1000.0:.2f}s: "
        f"started from {base_snapshot or 'template'}, uploaded {sync['files_uploaded']} and deleted "
        f"{sync['files_deleted']} file(s), reran {', '.join(sync['steps']) or 'no steps'} "
        f"{json.dumps(sync['timings_ms'])}, sleep={(snap.get('sleep_us') or 0) / 1000.0:.2f}ms, "
        f"ram={(snap.get('ram_kib') or 0) / 1024.0:.1f}MiB",
        flush=True,
    )
    return result


def prune_base_snapshots(
    client: VmmClient, project: str, *, keep_id: str, keep_base: int
) -> list[str]:
    """Prune old `vers-ci-base-<project>-*` snapshots beyond `keep_base` (and any unavailable ones)."""
    prefix = _base_prefix(project)
    pat = re.compile(re.escape(prefix) + r"[0-9a-f]{16}$")
    other_live: list[tuple[int, int, dict[str, Any]]] = []
    to_delete: list[dict[str, Any]] = []

    for idx, snap in enumerate(client.list_snapshots()):
        snap_name = snap.get("name") or ""
        if not pat.fullmatch(snap_name) or snap.get("id") == keep_id:
            continue
        if snap.get("state") == "unavailable":
            to_delete.append(snap)
        else:
            other_live.append((int(snap.get("age_secs", 0)), -idx, snap))

    other_live.sort(key=lambda item: (item[0], item[1]))
    to_delete.extend(item[2] for item in other_live[max(0, keep_base - 1) :])

    deleted_ids: list[str] = []
    for snap in to_delete:
        print(f"[build-base] Deleting old base snapshot {snap['id']} (name={snap['name']})", flush=True)
        _delete_quietly("snapshot", client.delete_snapshot, snap["id"])
        deleted_ids.append(str(snap["id"]))
    return deleted_ids


def build_base_snapshot(
    client: VmmClient,
    args: argparse.Namespace,
    tree: Tree,
    cache_key: str,
    cfg: VersCiConfig,
) -> dict[str, Any]:
    """Build or reuse the base snapshot for `cache_key`, then prune old bases beyond `keep_base`."""
    name = _base_prefix(cfg.project) + cache_key
    existing = None if args.force else client.find_snapshot_by_name(name)
    if existing is not None:
        print(f"[build-base] Reusing base snapshot {existing['id']} (name={name})", flush=True)
        result: dict[str, Any] = {"reused": True, "snapshot_id": existing["id"], "snapshot_name": name}
    else:
        tags = {"vers-ci": "build-base", "project": cfg.project, "cache_key": cache_key}
        result = {"reused": False} | snapshot_synced_guest(
            client,
            args,
            tree,
            cfg=cfg,
            name=name,
            base_snapshot=None,
            tags=tags,
            stage="base",
        )
    result["pruned_snapshot_ids"] = prune_base_snapshots(
        client,
        cfg.project,
        keep_id=result["snapshot_id"],
        keep_base=cfg.snapshots.keep_base,
    )
    return result


def cmd_cache_key(args: argparse.Namespace) -> int:
    cfg = _resolve_config(args)
    tree = checkout_tree(pathlib.Path(args.repo).resolve())
    info = _cache_key_from_args(args, tree, cfg)
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        print(info["cache_key"])
    return 0


def cmd_build_base(args: argparse.Namespace) -> int:
    cfg = _resolve_config(args)
    tree = checkout_tree(pathlib.Path(args.repo).resolve())
    client = VmmClient(args.vmm_url, api_key=args.api_key, prefer_direct_tap=args.prefer_direct_tap)
    template_rec: dict[str, Any] | None = None
    template_digest: str | None = None
    if cfg.template_ingest is not None:
        template_rec = ensure_template_ready(
            client,
            cfg.template_ingest,
            registry_username=os.environ.get("VERS_REGISTRY_USERNAME") or None,
            registry_password=os.environ.get("VERS_REGISTRY_PASSWORD") or None,
            stage="base",
        )
        template_digest = template_rec.get("manifest_digest") or template_rec.get("blob_sha256")
    key_info = _cache_key_from_args(args, tree, cfg, template_digest=template_digest)
    res = build_base_snapshot(client, args, tree, key_info["cache_key"], cfg=cfg)
    res["cache_key_info"] = key_info
    res["project"] = cfg.project
    res["template"] = cfg.template
    if template_rec is not None:
        res["template_record"] = {
            k: template_rec.get(k)
            for k in ("name", "image", "status", "manifest_digest", "blob_sha256", "size_mib")
        }
    if args.out:
        out_path = pathlib.Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"snapshot_id": res["snapshot_id"], "cache_key": key_info["cache_key"]}))
    return 0


def _run_one_file_vm(
    client: VmmClient,
    *,
    pr_snapshot_id: str,
    rel_file: str,
    guest_port: int,
    vm_timeout_secs: int,
    test_timeout_ms: int,
    keep_failed: bool,
    command_template: str | list[str],
    junit_format: str,
    extra_env: dict[str, str] | None = None,
    max_dirty_disk_mib: int | None = None,
) -> dict[str, Any]:
    """Resume one isolated micro-VM from the PR snapshot, execute 1 test file, delete VM."""
    t_e2e = time.monotonic()
    sbx_id: str | None = None
    resume_api_ms = 0.0
    vmm_clone_ms = 0.0
    delete_api_ms = 0.0
    guest_test_ms = 0.0

    try:
        t_res = time.monotonic()
        sbx = client.create_sandbox(
            snapshot=pr_snapshot_id,
            ports=[guest_port],
            network=True,
            timeout_secs=vm_timeout_secs,
            max_dirty_disk_mib=max_dirty_disk_mib,
            tags={"vers-ci": "worker", "file": rel_file[-60:]},
            http_timeout=60.0,
        )
        resume_api_ms = (time.monotonic() - t_res) * 1000.0
        sbx_id = sbx["id"]
        vmm_clone_ms = float(sbx.get("clone_us", 0)) / 1000.0
        port_url = client.sandbox_port_url(sbx, guest_port)

        run_body: dict[str, Any] = {
            "file": rel_file,
            "timeout_secs": max(10, vm_timeout_secs - 5),
            "test_timeout_ms": test_timeout_ms,
            "command_template": command_template,
            "junit_format": junit_format,
        }
        if extra_env:
            run_body["extra_env"] = extra_env

        t_run = time.monotonic()
        status, resp = client.guest_request_json(
            port_url,
            "POST",
            "/run",
            run_body,
            timeout=float(vm_timeout_secs + 15),
        )
        if status != 200 or not isinstance(resp, dict) or "exit_code" not in resp:
            error = resp.get("error") if isinstance(resp, dict) else None
            raise VmmError(f"Guest /run failed (HTTP {status}): {error or resp}", status=status)
        guest_test_ms = float(resp.get("guest_test_ms", (time.monotonic() - t_run) * 1000.0))

        ok = (
            bool(resp.get("ok"))
            and int(resp["exit_code"]) == 0
            and int(resp.get("tests_failed", 0)) == 0
        )
        if sbx_id and (ok or not keep_failed):
            t_del = time.monotonic()
            _delete_quietly("sandbox", client.delete_sandbox, sbx_id)
            delete_api_ms = (time.monotonic() - t_del) * 1000.0
            sbx_id = None

        return {
            "file": rel_file,
            "ok": ok,
            "exit_code": int(resp["exit_code"]),
            "error": resp.get("error"),
            "tests_passed": int(resp.get("tests_passed", 0)),
            "tests_failed": int(resp.get("tests_failed", 0)),
            "tests_skipped": int(resp.get("tests_skipped", 0)),
            "cases": resp.get("cases", []),
            "stdout": resp.get("stdout", ""),
            "stderr": resp.get("stderr", ""),
            "resume_api_ms": round(resume_api_ms, 3),
            "vmm_clone_ms": round(vmm_clone_ms, 3),
            "guest_test_ms": round(guest_test_ms, 3),
            "delete_api_ms": round(delete_api_ms, 3),
            "e2e_vm_ms": round((time.monotonic() - t_e2e) * 1000.0, 3),
            "kept_alive": bool(sbx_id is not None and keep_failed),
        }
    except Exception as exc:
        if sbx_id and not keep_failed:
            t_del = time.monotonic()
            _delete_quietly("sandbox", client.delete_sandbox, sbx_id)
            delete_api_ms = (time.monotonic() - t_del) * 1000.0
            sbx_id = None
        return {
            "file": rel_file,
            "ok": False,
            "exit_code": -1,
            "error": f"{type(exc).__name__}: {exc}",
            "tests_passed": 0,
            "tests_failed": 0,
            "tests_skipped": 0,
            "cases": [],
            "stdout": "",
            "stderr": "",
            "resume_api_ms": round(resume_api_ms, 3),
            "vmm_clone_ms": round(vmm_clone_ms, 3),
            "guest_test_ms": round(guest_test_ms, 3),
            "delete_api_ms": round(delete_api_ms, 3),
            "e2e_vm_ms": round((time.monotonic() - t_e2e) * 1000.0, 3),
            "kept_alive": bool(sbx_id is not None and keep_failed),
        }


def cmd_run(args: argparse.Namespace) -> int:
    repo_dir = pathlib.Path(args.repo).resolve()
    cfg = _resolve_config(args)
    client = VmmClient(
        args.vmm_url,
        api_key=args.api_key,
        prefer_direct_tap=args.prefer_direct_tap,
    )

    if cfg.test.command is None:
        raise ConfigError("Set `test` / `[test].command` in vers-ci.toml or pass --test-command")

    if not cfg.test.patterns and not args.file and not args.file_list:
        raise ConfigError(
            "No test file pattern configured or inferred; set `[test].pattern` in vers-ci.toml or pass --pattern"
        )

    tree = checkout_tree(repo_dir)
    files = discover_test_files(
        repo_dir,
        patterns=cfg.test.patterns,
        tree=tree,
        explicit_files=args.file or None,
        file_list_path=pathlib.Path(args.file_list) if args.file_list else None,
        offset=args.offset,
        max_files=args.max_files,
    )
    if not files:
        print("ERROR: No test files matched the given pattern(s).", file=sys.stderr)
        return 2
    if cfg.test.patterns_inferred and not args.file and not args.file_list:
        preview = ", ".join(cfg.test.patterns[:4]) + ("..." if len(cfg.test.patterns) > 4 else "")
        print(
            f"[run] Discovered {len(files)} test file(s) via inferred patterns ({preview}); "
            "set [test].pattern in vers-ci.toml to customize",
            flush=True,
        )
    elif not args.file and not args.file_list and len(cfg.test.patterns) > 1:
        for pat in cfg.test.patterns:
            if not select(tree, [pat]):
                print(f"[run] Warning: test pattern {pat!r} matched 0 files", file=sys.stderr, flush=True)

    template_digest: str | None = None
    if cfg.template_ingest is not None:
        template_rec = ensure_template_ready(
            client,
            cfg.template_ingest,
            registry_username=os.environ.get("VERS_REGISTRY_USERNAME") or None,
            registry_password=os.environ.get("VERS_REGISTRY_PASSWORD") or None,
            stage="pr",
        )
        template_digest = template_rec.get("manifest_digest") or template_rec.get("blob_sha256")

    key_info = _cache_key_from_args(args, tree, cfg, template_digest=template_digest)
    base_name = _base_prefix(cfg.project) + key_info["cache_key"]
    base_snap_id = args.base_snapshot
    if not base_snap_id:
        existing = client.find_snapshot_by_name(base_name)
        base_snap_id = existing["id"] if existing else None
        if base_snap_id is None:
            print(f"[run] No base snapshot named {base_name}; preparing clean from template", flush=True)
    pr_snapshot_meta = snapshot_synced_guest(
        client,
        args,
        tree,
        cfg=cfg,
        name=f"vers-ci-pr-{args.pr_id}-{int(time.time())}",
        base_snapshot=base_snap_id,
        require_base=bool(args.base_snapshot),
        tags={"vers-ci": "pr-stage", "project": cfg.project, "pr": args.pr_id},
        stage="pr",
    )
    pr_snapshot_id = pr_snapshot_meta["snapshot_id"]

    print(
        f"[run] Fanning out {len(files)} test file(s) 1-file-per-VM "
        f"(concurrency={cfg.test.concurrency}, snapshot={pr_snapshot_id})...",
        flush=True,
    )

    t_fanout = time.monotonic()
    results: list[dict[str, Any]] = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=cfg.test.concurrency) as pool:
            future_map = {
                pool.submit(
                    _run_one_file_vm,
                    client,
                    pr_snapshot_id=pr_snapshot_id,
                    rel_file=f,
                    guest_port=cfg.sandbox.guest_port,
                    vm_timeout_secs=cfg.test.timeout_secs,
                    test_timeout_ms=cfg.test.test_timeout_ms,
                    keep_failed=args.keep_failed,
                    command_template=cfg.test.command,
                    junit_format=cfg.test.junit_format,
                    extra_env=cfg.pr.env or None,
                    max_dirty_disk_mib=cfg.sandbox.max_dirty_disk_mib,
                ): f
                for f in files
            }
            done_count = 0
            for fut in concurrent.futures.as_completed(future_map):
                res = fut.result()
                results.append(res)
                done_count += 1
                status_tag = "PASS" if res["ok"] else "FAIL"
                print(
                    f"  [{done_count:>3}/{len(files)}] {status_tag} {res['file']} "
                    f"(resume={res['resume_api_ms']:.1f}ms clone={res['vmm_clone_ms']:.2f}ms "
                    f"test={res['guest_test_ms']:.0f}ms e2e={res['e2e_vm_ms']:.0f}ms "
                    f"cases={res['tests_passed']}p/{res['tests_failed']}f)",
                    flush=True,
                )
                if (
                    res["ok"]
                    and res["tests_passed"] == 0
                    and res["tests_failed"] == 0
                    and res["tests_skipped"] == 0
                ):
                    print(
                        f"  [run] Warning: {res['file']} exited 0 with 0 tests executed",
                        file=sys.stderr,
                        flush=True,
                    )
    finally:
        if cfg.snapshots.cleanup_pr:
            _delete_quietly("snapshot", client.delete_snapshot, pr_snapshot_id)

    fanout_wall_s = time.monotonic() - t_fanout
    results.sort(key=lambda r: r["file"])

    files_passed = sum(1 for r in results if r["ok"])
    files_errored = sum(1 for r in results if not r["ok"] and r.get("error") and r.get("exit_code") == -1)
    files_failed = len(results) - files_passed - files_errored
    tests_passed = sum(int(r.get("tests_passed", 0)) for r in results)
    tests_failed = sum(int(r.get("tests_failed", 0)) for r in results)
    tests_skipped = sum(int(r.get("tests_skipped", 0)) for r in results)
    all_passed = files_passed == len(results)

    report = {
        "summary_title": f"vers-ci Test Summary ({cfg.project})",
        "project": cfg.project,
        "template": cfg.template,
        "summary": {
            "all_passed": all_passed,
            "files_total": len(results),
            "files_passed": files_passed,
            "files_failed": files_failed,
            "files_errored": files_errored,
            "tests_passed": tests_passed,
            "tests_failed": tests_failed,
            "tests_skipped": tests_skipped,
            "concurrency": cfg.test.concurrency,
            "fanout_wall_s": round(fanout_wall_s, 3),
            "vms_per_sec": round(len(results) / fanout_wall_s, 3) if fanout_wall_s > 0 else 0.0,
        },
        "cache_key": key_info["cache_key"],
        "base_snapshot_id": base_snap_id,
        "pr_snapshot": pr_snapshot_meta,
        "latency_ms": {
            "resume_api": summarize_latencies([float(r["resume_api_ms"]) for r in results]),
            "vmm_clone": summarize_latencies([float(r["vmm_clone_ms"]) for r in results]),
            "guest_test": summarize_latencies([float(r["guest_test_ms"]) for r in results]),
            "delete_api": summarize_latencies([float(r["delete_api_ms"]) for r in results]),
            "e2e_vm": summarize_latencies([float(r["e2e_vm_ms"]) for r in results]),
        },
        "results": results,
    }

    if args.junit_xml:
        write_junit_xml(
            pathlib.Path(args.junit_xml),
            suite_name=cfg.test.suite_name,
            results=results,
            total_wall_s=fanout_wall_s,
        )
        print(f"[run] Wrote JUnit XML -> {args.junit_xml}", flush=True)

    if args.json_out:
        jp = pathlib.Path(args.json_out)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"[run] Wrote JSON report -> {args.json_out}", flush=True)

    md_summary = format_markdown_summary(report)
    print("\n" + md_summary, flush=True)

    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary:
        with open(gh_summary, "a", encoding="utf-8") as fh:
            fh.write(md_summary)

    return 0 if all_passed else 1


def cmd_list_snapshots(args: argparse.Namespace) -> int:
    client = VmmClient(args.vmm_url, api_key=args.api_key)
    print(json.dumps(client.list_snapshots(), indent=2))
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    if not args.vmm_url:
        raise ConfigError("Pass --vmm-url or set VERS_VMM_URL to inspect an endpoint")
    client = VmmClient(args.vmm_url, api_key=args.api_key)
    caps, used_fallback = fetch_capabilities_or_fallback(client)
    if args.json:
        out = dict(caps)
        if used_fallback:
            out["fallback"] = True
        print(json.dumps(out, indent=2))
        return 0

    print(f"Endpoint: {args.vmm_url}")
    if used_fallback:
        print("  (Note: endpoint does not expose /v1/capabilities; showing partial fallback info)")
    comp = caps.get("compute")
    if isinstance(comp, dict):
        print("Compute ceilings:")
        print(
            f"  ram_mib={comp.get('ram_mib')} vcpus={comp.get('vcpus')} "
            f"overlay_mb={comp.get('min_overlay_mb')}..{comp.get('max_overlay_mb')} "
            f"max_dirty_disk_mib={comp.get('max_dirty_disk_mib')}"
        )
        print(
            f"  max_session_ram_mib={comp.get('max_session_ram_mib')} "
            f"max_tenant_snapshot_ram_mib={comp.get('max_tenant_snapshot_ram_mib')} "
            f"max_tenant_sandboxes={comp.get('max_tenant_sandboxes')} "
            f"max_tenant_snapshots={comp.get('max_tenant_snapshots')}"
        )
    rl = caps.get("rate_limits")
    if isinstance(rl, dict):
        print(
            f"Rate limits: max_in_flight={rl.get('max_in_flight')} "
            f"rps={rl.get('rps')} burst={rl.get('burst')}"
        )
    tmpls = caps.get("templates") or {}
    if isinstance(tmpls, dict):
        oci_en = tmpls.get("oci_ingest_enabled")
        print(
            f"Templates: oci_ingest_enabled={oci_en} "
            f"default_format={tmpls.get('default_format')} "
            f"size_mib={tmpls.get('min_size_mib')}..{tmpls.get('max_size_mib')} "
            f"max_per_tenant={tmpls.get('max_templates_per_tenant')}"
        )
        avail = tmpls.get("available") or []
        if avail:
            for item in avail:
                name = item.get("name", "?")
                status = item.get("status", "ready")
                extras = []
                if item.get("image"):
                    extras.append(f"image={item['image']}")
                if item.get("size_mib"):
                    extras.append(f"size_mib={item['size_mib']}")
                if item.get("format"):
                    extras.append(f"format={item['format']}")
                suffix = f" ({', '.join(extras)})" if extras else ""
                print(f"  - {name} [{status}]{suffix}")
        else:
            print("  (none)")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    repo_dir = pathlib.Path(args.repo).resolve()
    cfg = _resolve_config(args)
    tree = checkout_tree(repo_dir)
    key_info = _cache_key_from_args(args, tree, cfg)

    errors: list[str] = []
    warnings: list[str] = []

    if cfg.test.command is None:
        errors.append("No test command configured (set `test` or `[test].command` in vers-ci.toml)")

    files: list[str] = []
    if not cfg.test.patterns:
        errors.append("No test file pattern configured or inferred (set `[test].pattern`)")
    else:
        files = discover_test_files(repo_dir, patterns=cfg.test.patterns, tree=tree)
        if not files:
            errors.append(f"No test files matched patterns: {cfg.test.patterns}")
        elif not cfg.test.patterns_inferred and len(cfg.test.patterns) > 1:
            for pat in cfg.test.patterns:
                if not select(tree, [pat]):
                    warnings.append(f"Explicit test pattern {pat!r} matched 0 files")

    caps: dict[str, Any] | None = None
    used_fallback = False
    vmm_url = (args.vmm_url or "").strip()
    if vmm_url:
        client = VmmClient(vmm_url, api_key=args.api_key)
        caps, used_fallback = fetch_capabilities_or_fallback(client)
        comp = caps.get("compute") if isinstance(caps, dict) else None
        rl = caps.get("rate_limits") if isinstance(caps, dict) else None
        tmpls = caps.get("templates") if isinstance(caps, dict) else None

        if isinstance(comp, dict):
            max_overlay = comp.get("max_overlay_mb")
            if cfg.sandbox.overlay_mb is not None and isinstance(max_overlay, int):
                if cfg.sandbox.overlay_mb > max_overlay:
                    errors.append(
                        f"sandbox.overlay_mb ({cfg.sandbox.overlay_mb}) exceeds endpoint "
                        f"max_overlay_mb ({max_overlay}); requests above {max_overlay} MiB are clamped"
                    )
            max_dirty = comp.get("max_dirty_disk_mib")
            if cfg.sandbox.max_dirty_disk_mib is not None and isinstance(max_dirty, int) and max_dirty > 0:
                if cfg.sandbox.max_dirty_disk_mib > max_dirty:
                    warnings.append(
                        f"sandbox.max_dirty_disk_mib ({cfg.sandbox.max_dirty_disk_mib}) exceeds "
                        f"endpoint max_dirty_disk_mib ({max_dirty})"
                    )
            max_sbx = comp.get("max_tenant_sandboxes")
            if isinstance(max_sbx, int) and max_sbx > 0 and cfg.test.concurrency > max_sbx:
                warnings.append(
                    f"test.concurrency ({cfg.test.concurrency}) exceeds endpoint "
                    f"max_tenant_sandboxes ({max_sbx})"
                )

        if isinstance(rl, dict):
            max_if = rl.get("max_in_flight")
            if isinstance(max_if, int) and max_if > 0 and cfg.test.concurrency * 2 > max_if:
                warnings.append(
                    f"test.concurrency ({cfg.test.concurrency}) may hit rate_limits.max_in_flight "
                    f"({max_if}); recommended max_in_flight >= 2 * concurrency"
                )

        if isinstance(tmpls, dict):
            if cfg.template_ingest is not None:
                if tmpls.get("oci_ingest_enabled") is False:
                    errors.append(
                        "vers-ci.toml configures OCI image ingestion, but endpoint reports "
                        "oci_ingest_enabled=false"
                    )
                max_sz = tmpls.get("max_size_mib")
                if (
                    cfg.template_ingest.size_mib is not None
                    and isinstance(max_sz, int)
                    and cfg.template_ingest.size_mib > max_sz
                ):
                    errors.append(
                        f"template.size_mib ({cfg.template_ingest.size_mib}) exceeds endpoint "
                        f"max_size_mib ({max_sz})"
                    )
            elif cfg.template:
                avail_names = {
                    str(t.get("name"))
                    for t in (tmpls.get("available") or [])
                    if isinstance(t, dict) and t.get("name")
                }
                if avail_names and cfg.template not in avail_names:
                    warnings.append(
                        f"template {cfg.template!r} not listed in endpoint available templates "
                        f"({sorted(avail_names)})"
                    )

    ok = (len(errors) == 0) and (not args.strict or len(warnings) == 0)
    report: dict[str, Any] = {
        "ok": ok,
        "config_path": str(cfg.config_path) if cfg.config_path else None,
        "project": cfg.project,
        "template": cfg.template,
        "template_image": cfg.template_ingest.image if cfg.template_ingest else None,
        "cache_key": key_info["cache_key"],
        "files_matched": len(files),
        "patterns": cfg.test.patterns,
        "patterns_inferred": cfg.test.patterns_inferred,
        "concurrency": cfg.test.concurrency,
        "endpoint_checked": bool(vmm_url),
        "capabilities_fallback": used_fallback,
        "errors": errors,
        "warnings": warnings,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Config: {cfg.config_path or '(defaults)'}")
        print(
            f"Project: {cfg.project} | Template: {cfg.template or 'default'}"
            + (f" (image={cfg.template_ingest.image})" if cfg.template_ingest else "")
        )
        print(
            f"Cache key: {key_info['cache_key']} | Matched test files: {len(files)} "
            f"| Concurrency: {cfg.test.concurrency}"
        )
        if vmm_url:
            print(f"Endpoint checked: {vmm_url}" + (" (fallback)" if used_fallback else ""))
        for w in warnings:
            print(f"WARNING: {w}", file=sys.stderr)
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        print("Result: OK" if ok else "Result: FAILED")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="vers-ci",
        description="1-file-per-VM CI test runner backed by Burst / vers-vmm warm-RAM snapshots",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    p_key = sub.add_parser("cache-key", help="Compute deterministic base-snapshot cache key")
    p_key.add_argument("--repo", default=".")
    p_key.add_argument("--config", default=None)
    p_key.add_argument("--template", default=None)
    p_key.add_argument("--image", default=None)
    p_key.add_argument("--cache-glob", action="append")
    p_key.add_argument("--setup-cmd", default=None)
    p_key.add_argument("--salt", default="")
    p_key.add_argument("--json", action="store_true")
    p_key.set_defaults(func=cmd_cache_key)

    p_base = sub.add_parser("build-base", help="Prepare base sandbox and capture warm-RAM base snapshot")
    p_base.add_argument("--repo", default=".")
    p_base.add_argument("--config", default=None)
    p_base.add_argument("--vmm-url", default=os.environ.get("VERS_VMM_URL", "http://127.0.0.1:18930"))
    p_base.add_argument("--api-key", default=os.environ.get("VERS_API_KEY", ""))
    p_base.add_argument("--template", default=None)
    p_base.add_argument("--image", default=None)
    p_base.add_argument("--template-size-mib", type=int, default=None)
    p_base.add_argument("--template-format", choices=["erofs", "ext4"], default=None)
    p_base.add_argument("--force-rebuild-template", action="store_true")
    p_base.add_argument("--guest-port", type=int, default=None)
    p_base.add_argument("--overlay-mb", type=int, default=None)
    p_base.add_argument("--max-dirty-disk-mib", type=int, default=None)
    p_base.add_argument("--cache-glob", action="append")
    p_base.add_argument("--setup-cmd", default=None)
    p_base.add_argument("--salt", default="")
    p_base.add_argument("--force", action="store_true")
    p_base.add_argument("--project", default=None)
    p_base.add_argument("--keep-base", type=int, default=None)
    p_base.add_argument("--prepare-timeout-secs", type=int, default=None)
    p_base.add_argument("--prefer-direct-tap", action="store_true")
    p_base.add_argument("--out", default=None)
    p_base.set_defaults(func=cmd_build_base)

    p_run = sub.add_parser("run", help="Sync sandbox to checkout -> PR snapshot -> 1-file-per-VM fan-out")
    p_run.add_argument("--repo", default=".")
    p_run.add_argument("--config", default=None)
    p_run.add_argument("--vmm-url", default=os.environ.get("VERS_VMM_URL", "http://127.0.0.1:18930"))
    p_run.add_argument("--api-key", default=os.environ.get("VERS_API_KEY", ""))
    p_run.add_argument("--template", default=None)
    p_run.add_argument("--image", default=None)
    p_run.add_argument("--template-size-mib", type=int, default=None)
    p_run.add_argument("--template-format", choices=["erofs", "ext4"], default=None)
    p_run.add_argument("--force-rebuild-template", action="store_true")
    p_run.add_argument("--base-snapshot", default=None)
    p_run.add_argument("--project", default=None)
    p_run.add_argument("--prepare-timeout-secs", type=int, default=None)
    p_run.add_argument("--pr-id", default=os.environ.get("GITHUB_RUN_ID", "local"))
    p_run.add_argument("--keep-pr-snapshot", action="store_true")
    p_run.add_argument("--pattern", action="append", default=[])
    p_run.add_argument("--test-command", default=None)
    p_run.add_argument("--junit-format", choices=["auto", "bun", "pytest", "generic"], default=None)
    p_run.add_argument("--setup-cmd", default=None)
    p_run.add_argument("--prep-cmd", default=None)
    p_run.add_argument("--cache-glob", action="append")
    p_run.add_argument("--file", action="append", default=[])
    p_run.add_argument("--file-list", default=None)
    p_run.add_argument("--offset", type=int, default=0)
    p_run.add_argument("--max-files", type=int, default=None)
    p_run.add_argument("-c", "--concurrency", type=int, default=None)
    p_run.add_argument("--guest-port", type=int, default=None)
    p_run.add_argument("--overlay-mb", type=int, default=None)
    p_run.add_argument("--max-dirty-disk-mib", type=int, default=None)
    p_run.add_argument("--vm-timeout-secs", type=int, default=None)
    p_run.add_argument("--test-timeout-ms", type=int, default=None)
    p_run.add_argument("--keep-failed", action="store_true")
    p_run.add_argument("--prefer-direct-tap", action="store_true")
    p_run.add_argument("--junit-xml", default=None)
    p_run.add_argument("--suite-name", default=None)
    p_run.add_argument("--json-out", default=None)
    p_run.add_argument("--salt", default="")
    p_run.set_defaults(func=cmd_run)

    p_ls = sub.add_parser("list-snapshots", help="List live snapshots on vers-vmm")
    p_ls.add_argument("--vmm-url", default=os.environ.get("VERS_VMM_URL", "http://127.0.0.1:18930"))
    p_ls.add_argument("--api-key", default=os.environ.get("VERS_API_KEY", ""))
    p_ls.set_defaults(func=cmd_list_snapshots)

    p_insp = sub.add_parser(
        "inspect", help="Inspect endpoint compute ceilings, rate limits, and available templates"
    )
    p_insp.add_argument("--vmm-url", default=os.environ.get("VERS_VMM_URL", ""))
    p_insp.add_argument("--api-key", default=os.environ.get("VERS_API_KEY", ""))
    p_insp.add_argument("--json", action="store_true")
    p_insp.set_defaults(func=cmd_inspect)

    p_chk = sub.add_parser(
        "check",
        help="Validate vers-ci.toml, test discovery, and (optionally) endpoint ceilings",
    )
    p_chk.add_argument("--repo", default=".")
    p_chk.add_argument("--config", default=None)
    p_chk.add_argument("--vmm-url", default=os.environ.get("VERS_VMM_URL", ""))
    p_chk.add_argument("--api-key", default=os.environ.get("VERS_API_KEY", ""))
    p_chk.add_argument("--project", default=None)
    p_chk.add_argument("--template", default=None)
    p_chk.add_argument("--image", default=None)
    p_chk.add_argument("--pattern", action="append", default=[])
    p_chk.add_argument("--concurrency", type=int, default=None)
    p_chk.add_argument("--salt", default="")
    p_chk.add_argument("--strict", action="store_true", help="Treat warnings as errors")
    p_chk.add_argument("--json", action="store_true")
    p_chk.set_defaults(func=cmd_check)

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except (VmmError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
