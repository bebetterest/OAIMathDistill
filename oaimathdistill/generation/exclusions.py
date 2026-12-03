"""Run-local, content-bound exclusions that preserve original model assessments."""

import json
from pathlib import Path

from .core import check_keys, digest, require_text, save_json
from .execution import run_lock, utc_now


def candidate_hash(candidate):
    return digest({"messages": candidate["messages"], "construction": candidate["construction"]})


def load_exclusions(output, fingerprint):
    path = output / "exclusions.json"
    if not path.exists():
        return {}
    value = json.loads(path.read_text())
    check_keys(value, {"format_version", "run_fingerprint", "candidates"}, "exclusions")
    if value.get("format_version") != 1 or value.get("run_fingerprint") != fingerprint:
        raise ValueError("Exclusions belong to a different run or unsupported format")
    entries = value.get("candidates")
    if not isinstance(entries, dict):
        raise ValueError("Exclusions need a candidates object")
    for key, entry in entries.items():
        require_text(key, "excluded candidate id")
        check_keys(entry, {"candidate_sha256", "reason", "evidence_scope", "recorded_at_utc"}, "exclusion")
        for field in ("candidate_sha256", "reason", "evidence_scope", "recorded_at_utc"):
            require_text(entry.get(field), "exclusion." + field)
    return entries


def exclude_candidate(output: Path, candidate_id: str, reason: str, evidence_scope: str):
    require_text(reason, "exclusion reason")
    require_text(evidence_scope, "exclusion evidence scope")
    with run_lock(output, operation="exclude"):
        manifest = json.loads((output / "run.json").read_text())
        entries = load_exclusions(output, manifest["fingerprint"])
        selected = []
        for job in manifest["identity"]["jobs"]:
            path = output / "jobs" / job["id"] / "result.json"
            if path.exists():
                selected.extend(c for c in json.loads(path.read_text())["candidates"] if c["id"] == candidate_id)
        if len(selected) != 1:
            raise ValueError("Exclusion requires exactly one existing candidate with that id")
        sha = candidate_hash(selected[0])
        if candidate_id in entries:
            existing = entries[candidate_id]
            if (existing["candidate_sha256"], existing["reason"], existing["evidence_scope"]) != (sha, reason, evidence_scope):
                raise ValueError("An exclusion already exists with different content or reasons; inspect it explicitly")
            return existing
        entry = {"candidate_sha256": sha, "reason": reason, "evidence_scope": evidence_scope,
                 "recorded_at_utc": utc_now()}
        entries[candidate_id] = entry
        save_json(output / "exclusions.json", {"format_version": 1, "run_fingerprint": manifest["fingerprint"],
                  "candidates": entries})
        return entry
