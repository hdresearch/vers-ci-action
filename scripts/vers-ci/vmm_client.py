#!/usr/bin/env python3
"""Stdlib-only HTTP/1.1 client for vers-vmm / Burst Sandbox & Snapshot APIs."""
from __future__ import annotations

import http.client
import json
import time
import urllib.parse
from typing import Any


class VmmError(RuntimeError):
    """Raised when a vers-vmm or guest daemon HTTP call fails."""

    def __init__(self, message: str, status: int | None = None, body: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class VmmClient:
    """Thin, thread-safe-per-call HTTP/1.1 client for vers-vmm / Burst endpoints."""

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout: float = 60.0,
        prefer_direct_tap: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.parsed = urllib.parse.urlparse(self.base_url)
        if self.parsed.scheme not in ("http", "https"):
            raise ValueError(f"Unsupported vers-vmm URL scheme: {self.base_url}")
        self.api_key = api_key or ""
        self.timeout = timeout
        self.prefer_direct_tap = prefer_direct_tap

    def _auth_headers(self) -> dict[str, str]:
        if not self.api_key:
            return {}
        return {
            "Authorization": f"Bearer {self.api_key}",
            "X-API-Key": self.api_key,
        }

    def _open_conn(
        self, parsed: urllib.parse.ParseResult, timeout: float
    ) -> http.client.HTTPConnection:
        host = parsed.hostname or "127.0.0.1"
        if parsed.scheme == "https":
            port = parsed.port or 443
            return http.client.HTTPSConnection(host, port, timeout=timeout)
        port = parsed.port or 80
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> tuple[int, Any]:
        req_timeout = timeout if timeout is not None else self.timeout
        raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
        headers = {"Connection": "close", **self._auth_headers()}
        if body is not None:
            headers["Content-Type"] = "application/json"

        full_path = (self.parsed.path.rstrip("/") + "/" + path.lstrip("/")) if path else "/"
        conn = self._open_conn(self.parsed, req_timeout)
        try:
            conn.request(method, full_path, body=raw_body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise VmmError(f"{method} {full_path} failed: {type(exc).__name__}: {exc}") from exc
        finally:
            conn.close()

        text = data.decode("utf-8", errors="replace")
        try:
            parsed_body = json.loads(text) if text else {}
        except json.JSONDecodeError:
            parsed_body = {"raw": text}

        if resp.status >= 400:
            err_msg = (
                parsed_body.get("error")
                if isinstance(parsed_body, dict) and "error" in parsed_body
                else text[:400]
            )
            raise VmmError(
                f"{method} {full_path} -> HTTP {resp.status}: {err_msg}",
                status=resp.status,
                body=parsed_body,
            )
        return resp.status, parsed_body

    def healthz(self) -> dict[str, Any]:
        _, data = self.request_json("GET", "/healthz", timeout=10.0)
        return data

    def capabilities(self) -> dict[str, Any]:
        _, data = self.request_json("GET", "/v1/capabilities", timeout=15.0)
        return data

    def list_templates(self) -> list[dict[str, Any]]:
        _, data = self.request_json("GET", "/v1/templates", timeout=15.0)
        return list(data.get("templates", []))

    def get_template(self, name: str) -> dict[str, Any]:
        quoted = urllib.parse.quote(name, safe="")
        _, data = self.request_json("GET", f"/v1/templates/{quoted}", timeout=15.0)
        return data.get("template", data)

    def ingest_template(
        self,
        *,
        name: str,
        image: str,
        size_mib: int | None = None,
        fmt: str | None = None,
        force_rebuild: bool = False,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": name, "image": image}
        if size_mib is not None:
            payload["size_mib"] = size_mib
        if fmt:
            payload["format"] = fmt
        if force_rebuild:
            payload["force_rebuild"] = True
        if username and password:
            payload["username"] = username
            payload["password"] = password
        _, data = self.request_json("POST", "/v1/templates", payload, timeout=timeout)
        return data.get("template", data)

    def delete_template(self, name: str) -> None:
        quoted = urllib.parse.quote(name, safe="")
        try:
            self.request_json("DELETE", f"/v1/templates/{quoted}", timeout=15.0)
        except VmmError as exc:
            if exc.status != 404:
                raise

    def list_snapshots(self) -> list[dict[str, Any]]:
        _, data = self.request_json("GET", "/v1/snapshots", timeout=15.0)
        return list(data.get("snapshots", []))

    def find_snapshot_by_name(self, name: str) -> dict[str, Any] | None:
        # A durable snapshot that this node can't resume is still listed, as "unavailable".
        matches = [
            s
            for s in self.list_snapshots()
            if s.get("name") == name and s.get("state") != "unavailable"
        ]
        if not matches:
            return None
        # Prefer the newest snapshot (smallest age_secs).
        matches.sort(key=lambda s: s.get("age_secs", 0))
        return matches[0]

    def get_snapshot(self, snap_id: str) -> dict[str, Any]:
        _, data = self.request_json("GET", f"/v1/snapshots/{snap_id}", timeout=15.0)
        return data.get("snapshot", data)

    def delete_snapshot(self, snap_id: str) -> None:
        try:
            self.request_json("DELETE", f"/v1/snapshots/{snap_id}", timeout=15.0)
        except VmmError as exc:
            if exc.status != 404:
                raise

    def create_sandbox(
        self,
        *,
        name: str | None = None,
        template: str | None = None,
        snapshot: str | None = None,
        command: list[str] | None = None,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        ports: list[int] | None = None,
        network: bool = True,
        timeout_secs: int | None = None,
        overlay_mb: int | None = None,
        max_dirty_disk_mib: int | None = None,
        tags: dict[str, str] | None = None,
        http_timeout: float = 60.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"network": network}
        if name:
            payload["name"] = name
        if snapshot:
            payload["snapshot"] = snapshot
        else:
            if template:
                payload["template"] = template
            if overlay_mb is not None:
                payload["overlay_mb"] = overlay_mb
        if command is not None:
            payload["command"] = command
        if env:
            payload["env"] = env
        if cwd:
            payload["cwd"] = cwd
        if ports:
            payload["ports"] = ports
        if timeout_secs is not None:
            payload["timeout_secs"] = timeout_secs
        if max_dirty_disk_mib is not None:
            payload["max_dirty_disk_mib"] = max_dirty_disk_mib
        if tags:
            payload["tags"] = tags
        _, data = self.request_json("POST", "/v1/sandboxes", payload, timeout=http_timeout)
        return data.get("sandbox", data)

    def get_sandbox(self, sandbox_id: str) -> dict[str, Any]:
        _, data = self.request_json("GET", f"/v1/sandboxes/{sandbox_id}", timeout=15.0)
        return data.get("sandbox", data)

    def delete_sandbox(self, sandbox_id: str) -> None:
        try:
            self.request_json("DELETE", f"/v1/sandboxes/{sandbox_id}", timeout=15.0)
        except VmmError as exc:
            if exc.status != 404:
                raise

    def snapshot_sandbox(
        self,
        sandbox_id: str,
        *,
        name: str | None = None,
        stop: bool = True,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"stop": stop}
        if name:
            payload["name"] = name
        _, data = self.request_json(
            "POST",
            f"/v1/sandboxes/{sandbox_id}/snapshot",
            payload,
            timeout=timeout,
        )
        return data.get("snapshot", data)

    def sandbox_port_url(self, sandbox: dict[str, Any], port: int) -> str:
        key = str(port)
        direct_ports = sandbox.get("direct_ports") or {}
        ports = sandbox.get("ports") or {}
        if self.prefer_direct_tap and key in direct_ports:
            return str(direct_ports[key]).rstrip("/")
        if key in ports:
            return str(ports[key]).rstrip("/")
        if key in direct_ports:
            return str(direct_ports[key]).rstrip("/")
        slot_ip = sandbox.get("slot_ip")
        if slot_ip:
            return f"http://{slot_ip}:{port}"
        raise VmmError(f"Sandbox {sandbox.get('id')} has no reachable URL for port {port}")

    def guest_request_json(
        self,
        endpoint_base_url: str,
        method: str,
        path: str,
        body: dict[str, Any] | bytes | None = None,
        timeout: float = 120.0,
    ) -> tuple[int, Any]:
        """Send one HTTP/1.1 request to a guest daemon (via proxy or direct TAP).

        Never retries: a lost response doesn't mean that the guest didn't do the work, and running
        a test file twice in the same VM would let the runs disturb each other.

        Never sends the API key: the token in a proxy URL is all that vers-vmm checks, and its
        proxy passes `Authorization` on to the guest, where the PR's code could read it.
        """
        parsed = urllib.parse.urlparse(endpoint_base_url)
        full_path = parsed.path.rstrip("/") + "/" + path.lstrip("/")
        headers = {"Connection": "close"}
        if isinstance(body, bytes):
            raw_body = body
            headers["Content-Type"] = "application/octet-stream"
        elif body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        else:
            raw_body = b""

        conn = self._open_conn(parsed, timeout)
        try:
            conn.request(method, full_path, body=raw_body, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            text = resp.read().decode("utf-8", errors="replace")
        except (OSError, http.client.HTTPException) as exc:
            raise VmmError(f"Guest request {method} {path} failed: {type(exc).__name__}: {exc}") from exc
        finally:
            conn.close()
        try:
            return status, json.loads(text) if text else {}
        except json.JSONDecodeError:
            return status, {"raw": text}

    def wait_for_guest(self, endpoint_base_url: str, timeout: float) -> None:
        """Wait until the guest daemon answers, so that later requests need no connection retries."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                status, body = self.guest_request_json(endpoint_base_url, "GET", "/health", timeout=5.0)
                if status == 200:
                    return
                problem = f"HTTP {status}: {body}"
            except VmmError as exc:
                problem = str(exc)
            if time.monotonic() >= deadline:
                raise VmmError(f"Guest daemon did not answer within {timeout:.0f}s: {problem}")
            time.sleep(0.025)
