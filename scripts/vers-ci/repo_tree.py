#!/usr/bin/env python3
"""Describe and copy a repository's files, so a guest can be made identical to a CI checkout.

Shared by the runner (`vers_ci.py`) and the in-guest daemon, which must hash files the same way.
A tree is `{path: "<mode>:<sha256>"}`, where mode is `f` (file), `x` (executable) or `l` (symlink).
"""
from __future__ import annotations

import hashlib
import io
import os
import pathlib
import re
import shutil
import subprocess
import tarfile
from typing import Iterable

Tree = dict[str, str]


def _describe(root: pathlib.Path, rel: str) -> str | None:
    """Return a file's tree entry, or None if `rel` is not a file or symlink."""
    path = root / rel
    if path.is_symlink():
        return "l:" + hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    if not path.is_file():
        return None
    mode = "x" if path.stat().st_mode & 0o100 else "f"
    return f"{mode}:" + hashlib.sha256(path.read_bytes()).hexdigest()


def read_tree(root: pathlib.Path, paths: Iterable[str]) -> Tree:
    tree: Tree = {}
    for rel in paths:
        entry = _describe(root, rel)
        if entry is not None:
            tree[rel] = entry
    return tree


def checkout_tree(repo: pathlib.Path) -> Tree:
    """Describe a git checkout as it is on disk: tracked and untracked files, but no ignored ones."""
    out = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=repo,
        capture_output=True,
        check=True,
    ).stdout
    return read_tree(repo, sorted({os.fsdecode(p) for p in out.split(b"\0") if p}))


def tree_digest(tree: Tree) -> str:
    hasher = hashlib.sha256()
    for rel in sorted(tree):
        hasher.update(os.fsencode(rel) + b"\0" + tree[rel].encode() + b"\0")
    return hasher.hexdigest()


def _glob_regex(pattern: str) -> str:
    pattern = re.sub(r"(^|/)(\./)+", r"\1", pattern)
    out = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern[i:] == "**":
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        elif pattern[i] == "[":
            j = i + 1
            if j < len(pattern) and pattern[j] in ("!", "^"):
                j += 1
            if j < len(pattern) and pattern[j] == "]":
                j += 1
            while j < len(pattern) and pattern[j] != "]":
                j += 1
            if j >= len(pattern):
                out += r"\["
                i += 1
            else:
                stuff = pattern[i + 1 : j]
                negated = False
                if stuff.startswith(("!", "^")):
                    negated = True
                    stuff = stuff[1:]
                stuff = stuff.replace("\\", r"\\").replace("[", r"\[").replace("]", r"\]")
                if stuff.startswith("^"):
                    stuff = "\\" + stuff
                if negated:
                    out += f"(?!/)[^{stuff}]"
                else:
                    out += f"(?!/)[{stuff}]"
                i = j + 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return out


def select(tree: Tree, globs: Iterable[str]) -> Tree:
    """Return the entries matching any glob. `**/` matches any number of directories, and a
    final `**` matches everything below."""
    matcher = re.compile("|".join(f"(?:{_glob_regex(g)})" for g in globs) or r"(?!)")
    return {rel: entry for rel, entry in tree.items() if matcher.fullmatch(rel)}


def write_bundle(root: pathlib.Path, paths: Iterable[str]) -> bytes:
    """Pack files into a .tar.gz."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tar:
        for rel in paths:
            tar.add(root / rel, arcname=rel, recursive=False)
    return buf.getvalue()


def _check_relative(rel: str) -> None:
    pure = pathlib.PurePosixPath(rel)
    if not pure.parts or pure.is_absolute() or ".." in pure.parts:
        raise ValueError(f"Invalid relative path: {rel!r}")


def _remove(path: pathlib.Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _make_parents(root: pathlib.Path, rel: str) -> None:
    current = root
    for part in pathlib.PurePosixPath(rel).parts[:-1]:
        current = current / part
        # A file or symlink here was replaced by a directory.
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            current.unlink()
        current.mkdir(exist_ok=True)


def apply_changes(root: pathlib.Path, bundle: bytes, deleted: Iterable[str]) -> None:
    """Delete `deleted` and unpack `bundle` over `root`, leaving all other files alone."""
    for rel in deleted:
        _check_relative(rel)
        path = root / rel
        if any(p.is_symlink() for p in path.parents if p.is_relative_to(root) and p != root):
            continue  # The directory was replaced by a symlink, so the file is already gone.
        if path.is_symlink() or path.is_file():
            path.unlink()
        # Like git, don't leave empty directories behind.
        for parent in path.parents:
            if parent == root or not parent.is_dir() or any(parent.iterdir()):
                break
            parent.rmdir()
    if not bundle:
        return
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as tar:
        for member in tar:
            _check_relative(member.name)
            _make_parents(root, member.name)
            dest = root / member.name
            _remove(dest)
            if member.issym():
                os.symlink(member.linkname, dest)
                continue
            source = tar.extractfile(member)
            if source is None:
                raise ValueError(f"Unsupported file type in bundle: {member.name!r}")
            with source, open(dest, "wb") as fh:
                shutil.copyfileobj(source, fh)
            os.chmod(dest, 0o755 if member.mode & 0o100 else 0o644)
