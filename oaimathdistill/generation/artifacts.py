"""Lossless per-attempt ZIP storage with byte-identical payload deduplication."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import zipfile

ARCHIVE = "artifacts.zip"
INDEX = "manifest.json"


def _name(name):
    if (not isinstance(name, str) or not name or "#" in name or "\\" in name or
            PurePosixPath(name).is_absolute() or any(p in {"", ".", ".."} for p in name.split("/"))):
        raise ValueError("Artifact names must be safe relative paths")
    return name


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _index(bundle):
    value = json.loads(bundle.read(INDEX))
    if value.get("format_version") != 1 or not isinstance(value.get("files"), dict):
        raise ValueError("Unsupported artifact archive manifest")
    members = bundle.namelist()
    if len(members) != len(set(members)):
        raise ValueError("Duplicate archive members")
    expected = {INDEX}
    for name, item in value["files"].items():
        _name(name)
        member = item.get("member", "")
        if (not member.startswith("files/") or _name(member) not in members or
                type(item.get("bytes")) is not int or item["bytes"] < 0 or
                not isinstance(item.get("sha256"), str) or len(item["sha256"]) != 64):
            raise ValueError("Invalid artifact archive entry")
        expected.add(member)
    if set(members) != expected:
        raise ValueError("Unexpected artifact archive members")
    return value["files"]


def _read(bundle, entries, name):
    if name not in entries:
        raise FileNotFoundError(name)
    item = entries[name]
    data = bundle.read(item["member"])
    if len(data) != item["bytes"] or _sha(data) != item["sha256"]:
        raise ValueError(f"Artifact content hash mismatch: {name}")
    return data


def _loose(folder):
    if not folder.is_dir():
        raise FileNotFoundError(folder)
    result = {}
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise ValueError("Artifact compaction does not follow symbolic links")
        if path.name in {ARCHIVE, ARCHIVE + ".tmp"} and path.parent == folder:
            continue
        if path.is_file():
            result[_name(path.relative_to(folder).as_posix())] = path
    return result


def artifact_names(folder: Path):
    names = set(_loose(folder))
    archive = folder / ARCHIVE
    if archive.is_file():
        with zipfile.ZipFile(archive) as bundle:
            names.update(_index(bundle))
    return sorted(names)


def read_artifact(folder: Path, name: str) -> bytes:
    """Read a logical file from a loose attempt or its verified compact archive."""
    _name(name)
    path = folder / name
    if path.is_file():
        if path.is_symlink() or not path.resolve().is_relative_to(folder.resolve()):
            raise ValueError("Artifact escapes its attempt directory")
        return path.read_bytes()
    archive = folder / ARCHIVE
    if not archive.is_file():
        raise FileNotFoundError(path)
    with zipfile.ZipFile(archive) as bundle:
        return _read(bundle, _index(bundle), name)


def artifact_json(folder: Path, name: str):
    return json.loads(read_artifact(folder, name))


def artifact_reference(root: Path, folder: Path, name: str) -> str:
    _name(name)
    if (folder / name).is_file():
        return (folder / name).relative_to(root).as_posix()
    return (folder / ARCHIVE).relative_to(root).as_posix() + "#" + name


def read_reference(root: Path, reference: str) -> bytes:
    """Resolve a traces.jsonl file reference, including archive.zip#logical-name."""
    relative, marker, name = reference.partition("#")
    _name(relative)
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Artifact reference escapes its run directory")
    if marker:
        if path.name != ARCHIVE:
            raise ValueError("Unsupported artifact archive reference")
        return read_artifact(path.parent, name)
    return path.read_bytes()


def compact_attempt(folder: Path) -> dict:
    """Publish and verify an archive before removing any loose payload files."""
    loose = _loose(folder)
    archive, temporary = folder / ARCHIVE, folder / (ARCHIVE + ".tmp")
    if archive.exists():
        with zipfile.ZipFile(archive) as bundle:
            entries = _index(bundle)
            for name in entries:
                _read(bundle, entries, name)
            for name, path in loose.items():
                if name not in entries or path.read_bytes() != _read(bundle, entries, name):
                    raise ValueError("Loose artifact differs from an existing archive; preserve both and inspect")
        # Recovery after interruption between publishing the archive and unlinking duplicates.
        for path in loose.values():
            path.unlink()
        temporary.unlink(missing_ok=True)
        return {"files": len(entries), "stored_payloads": len({v["member"] for v in entries.values()}),
                "original_bytes": sum(v["bytes"] for v in entries.values()), "archive_bytes": archive.stat().st_size}
    entries, payloads = {}, {}
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
            for name, path in loose.items():
                data = path.read_bytes()
                sha = _sha(data)
                key = (sha, len(data))
                if key not in payloads:
                    member = "files/" + name
                    payloads[key] = member
                    bundle.writestr(member, data)
                entries[name] = {"member": payloads[key], "sha256": sha, "bytes": len(data)}
            bundle.writestr(INDEX, json.dumps({"format_version": 1, "files": entries}, sort_keys=True))
        with temporary.open("rb") as stream:
            import os
            os.fsync(stream.fileno())
        with zipfile.ZipFile(temporary) as bundle:
            stored = _index(bundle)
            for name, path in loose.items():
                if path.read_bytes() != _read(bundle, stored, name):
                    raise ValueError("Artifact changed during compaction; loose files have been retained")
        temporary.replace(archive)
        for path in loose.values():
            path.unlink()
        # Remove only empty nested directories left by archived custom-backend artifacts.
        for path in sorted(folder.rglob("*"), reverse=True):
            if path.is_dir():
                try:
                    path.rmdir()
                except OSError:
                    pass
    finally:
        temporary.unlink(missing_ok=True)
    return {"files": len(entries), "stored_payloads": len(payloads),
            "original_bytes": sum(v["bytes"] for v in entries.values()), "archive_bytes": archive.stat().st_size}
