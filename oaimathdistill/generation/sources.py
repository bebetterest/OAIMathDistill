"""Read native source paths and optional fragments without executing TeX."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from oaimathdistill.extract_sources import SOURCE_SUFFIXES, inventory
from .core import check_keys, require_text, text_hash, file_hash, positive
from .tex import TexDocument
from .references import ReferenceIndex, render_links


@dataclass
class Source:
    id: str
    mode: str
    root: Path
    text: str
    blocks: list[dict]
    files: dict[str, dict]
    provenance: dict
    references: list[dict] = field(default_factory=list)

    def snapshot(self) -> dict:
        return {"id": self.id, "mode": self.mode, "text_sha256": text_hash(self.text),
                "blocks": self.blocks, "files": self.files, "provenance": self.provenance,
                "references": self.references}

    def assert_unchanged(self) -> None:
        for item in self.files.values():
            if file_hash(Path(item["absolute_path"])) != item["sha256"]:
                raise ValueError(f"Source changed during the run: {item['path']}")

    def _read_ranges(self, evidence: list[dict]) -> list[dict]:
        """Resolve original ranges without imposing candidate focus requirements."""
        verified = []
        for ref in evidence:
            item = self.files.get(ref["path"])
            if item is None:
                raise ValueError(f"Evidence is outside the selected native files: {ref['path']}")
            start, end = ref["start_line"], ref["end_line"]
            if type(start) is not int or type(end) is not int or not 1 <= start <= end <= item["lines"]:
                raise ValueError(f"Invalid source range: {ref}")
            if not any(
                b["path"] == ref["path"] and b["start_line"] <= start <= end <= b["end_line"]
                for b in self.blocks
            ):
                raise ValueError("Fragment evidence extends beyond the supplied ranges")
            lines = Path(item["absolute_path"]).read_bytes().decode("utf-8").splitlines(keepends=True)
            text = "".join(lines[start - 1:end])
            verified.append({**ref, "sha256": text_hash(text), "text": text})
        return verified

    def check_evidence(self, evidence: list[dict]) -> list[dict]:
        if self.files and not evidence:
            raise ValueError("File-backed candidates need at least one original file/line citation")
        verified = self._read_ranges(evidence)
        if self.blocks:
            focal = self.provenance.get("selection", {}).get("focal_blocks", self.blocks)
            if not any(ref["path"] == block["path"] and ref["start_line"] <= block["end_line"] and
                       ref["end_line"] >= block["start_line"] for ref in verified for block in focal):
                locations = "; ".join(f"{b['path']}:{b['start_line']}-{b['end_line']}" for b in focal)
                raise ValueError("Focused fragment evidence must overlap the selected focal unit: " + locations +
                                 ". Base the task on an actual focal statement, citing it and its dependencies; "
                                 "do not add an unrelated citation. Return no candidate if unsuitable.")
        return verified

    @staticmethod
    def render_ranges(ranges: list[dict], *, numbered=False) -> str:
        return "\n\n".join(
            f"{ref['path']}:{ref['start_line']}-{ref['end_line']}\n" +
            ("\n".join(f"{number}: {line}" for number, line in
                       enumerate(ref["text"].splitlines(), ref["start_line"])) if numbered else ref["text"])
            for ref in ranges
        )

    def numbered_material(self) -> str:
        """Add original-file addresses to teacher text, keeping student text unchanged."""
        if not self.blocks:
            return self.text
        selection = self.provenance.get("selection", {})
        note = ("Line prefixes are original file line numbers, not part of the TeX. "
                "Cite these numbers; do not count lines in the assembled prompt.\n\n")
        if not selection.get("focal_blocks"):
            return note + self.render_ranges(self._read_ranges(self.blocks), numbered=True)
        parts = []
        if selection.get("context_blocks"):
            parts.append("Supporting context (definitions and assumptions, not the task focus):\n" +
                         self.render_ranges(self._read_ranges(selection["context_blocks"]), numbered=True))
        elif selection.get("context_status") == "over_budget":
            parts.append(f"Supporting introduction omitted: {selection['available_context_characters']} characters "
                         f"exceed context_max_chars={selection['context_max_chars']}. Do not assume its contents.")
        parts.append("Focal passage:\n" +
                     self.render_ranges(self._read_ranges(selection["focal_blocks"]), numbered=True))
        return note + "\n\n".join(parts)

    def context_text(self, evidence: list[dict] | None = None) -> str:
        return self.numbered_material() + render_links(self.references)

    def student_material(self, evidence: list[dict] | None = None, *, policy="unit") -> dict:
        """Attach the complete supplied fragment and its source ranges."""
        if policy not in ("unit", "evidence"):
            raise ValueError("student_context must be unit or evidence")
        return {"text": self.text, "blocks": [dict(b) for b in self.blocks], "policy": "supplied_fragment"}

    def student_context(self, evidence: list[dict] | None = None, *, policy="unit") -> str:
        """Supply actual native content, without appending provenance-only links."""
        return self.student_material(evidence, policy=policy)["text"]


class SourceLoader:
    def __init__(self, project: Path, source_root: Path):
        self.project = project.resolve()
        self.source_root = source_root.resolve()
        self._catalogue: tuple[list[dict], dict] | None = None
        self.dependencies: set[Path] = set()
        self.manifest_selections: dict[str, dict] = {}

    def load_manifest(self, spec: dict[str, Any]) -> list[Source]:
        """Select a deterministic slice of a pinned, reusable native-source manifest."""
        check_keys(spec, {"id", "mode", "manifest", "unit", "offset", "limit", "max_chars",
                          "unit_policy", "context", "context_max_chars", "repository_url"}, "manifest source")
        require_text(spec.get("id"), "source id")
        mode = spec.get("mode", "fragment")
        if mode != "fragment":
            raise ValueError('Source mode must be "fragment"; select a native TeX file or use a manuscript manifest')
        offset = spec.get("offset", 0)
        if type(offset) is not int or offset < 0:
            raise ValueError("source.offset must be a nonnegative integer")
        limit = positive(spec["limit"], "source.limit", integer=True) if "limit" in spec else None
        if "max_chars" in spec:
            positive(spec["max_chars"], "source.max_chars", integer=True)
        manifest_path = (self.project / require_text(spec["manifest"], "source.manifest")).resolve()
        content = manifest_path.read_bytes().decode("utf-8")
        manifest = json.loads(content)
        check_keys(manifest, {"format_version", "source_revision", "ordering", "manuscripts", "excluded"}, "source manifest")
        if type(manifest.get("format_version")) is not int or manifest["format_version"] != 1:
            raise ValueError("Unsupported source manifest format_version")
        if manifest.get("ordering") != "manuscript_id_then_unit_index":
            raise ValueError("Source manifest ordering must be manuscript_id_then_unit_index")
        require_text(manifest.get("source_revision"), "manifest.source_revision")
        if self._catalogue is None:
            self._catalogue = inventory(self.source_root)
        if manifest["source_revision"] != self._catalogue[1]["source_revision"]:
            raise ValueError("Source manifest revision differs from the upstream checkout; update the source selection explicitly")
        entries, excluded = manifest.get("manuscripts"), manifest.get("excluded", [])
        if not isinstance(entries, list) or not entries or not isinstance(excluded, list):
            raise ValueError("Source manifest needs a nonempty manuscripts array and an excluded array")
        ids = set()
        for entry in entries:
            check_keys(entry, {"id", "path"}, "manifest manuscript")
            require_text(entry.get("id"), "manifest manuscript id")
            require_text(entry.get("path"), "manifest manuscript path")
            if entry["id"] in ids:
                raise ValueError("Source manifest manuscript ids must be unique")
            ids.add(entry["id"])
        unit_policy = self.load_unit_policy(spec, manifest, ids)
        for entry in excluded:
            check_keys(entry, {"id", "reason"}, "excluded manuscript")
            require_text(entry.get("id"), "excluded manuscript id")
            require_text(entry.get("reason"), "excluded manuscript reason")
            if entry["id"] in ids:
                raise ValueError("Source manifest exclusions must be unique and disjoint from selected manuscripts")
            ids.add(entry["id"])
        self.dependencies.add(manifest_path)
        manifest_key = str(manifest_path.relative_to(self.project)) if manifest_path.is_relative_to(self.project) else str(manifest_path)
        selected, index, raw_index, manuscript_ids, skipped = [], 0, 0, set(), []
        for entry in sorted(entries, key=lambda item: item["id"]):
            path = (self.source_root / entry["path"]).resolve()
            if not path.is_relative_to(self.source_root) or path.suffix != ".tex":
                raise ValueError("Source manifest paths must be native TeX inside source_root")
            child = {"id": f"{spec['id']}/{entry['id']}", "path": str(path),
                     "unit": spec.get("unit", "subsection"),
                     **{key: spec[key] for key in ("context", "context_max_chars", "repository_url") if key in spec}}
            units = self.load_many(child)
            exclusions = unit_policy.get(entry["id"], {})
            if any(number > len(units) for number in exclusions):
                raise ValueError(f"Unit policy index exceeds available units in {entry['id']}")
            for unit_number, source in enumerate(units, 1):
                raw_index += 1
                selection = source.provenance.setdefault("selection", {"source_id": child["id"],
                    "requested_unit": child["unit"], "unit_kind": "file", "unit_index": unit_number,
                    "available_units": len(units), "heading_path": [], "characters": len(source.text),
                    "focal_text_sha256": text_hash(source.text)})
                local_index = selection["unit_index"]
                if exclusion := exclusions.get(local_index):
                    if source.provenance["selection"]["focal_text_sha256"] != exclusion["text_sha256"]:
                        raise ValueError(f"Excluded unit changed: {source.id}; review the unit policy")
                    skipped.append({"source_id": source.id, **exclusion})
                    continue
                index += 1
                if index <= offset:
                    continue
                if "max_chars" in spec and len(source.text + render_links(source.references)) > spec["max_chars"]:
                    raise ValueError(f"Corpus unit {index} exceeds max_chars; select a different window or increase the limit")
                source.provenance.setdefault("selection", {"source_id": child["id"], "requested_unit": child["unit"],
                    "unit_kind": "file", "unit_index": 1, "available_units": 1, "heading_path": [],
                    "characters": len(source.text)})
                source.provenance["selection"].update({"corpus_unit_index": index,
                    "corpus_raw_unit_index": raw_index,
                    "manifest_path": manifest_key, "manifest_sha256": text_hash(content),
                    "manifest_source_revision": manifest["source_revision"]})
                selected.append(source)
                manuscript_ids.add(entry["id"])
                if limit is not None and len(selected) == limit:
                    break
            if limit is not None and len(selected) == limit:
                break
        if not selected or (limit is not None and len(selected) != limit):
            raise ValueError(f"Only {len(selected)} units available after offset {offset}; reduce the requested offset/limit")
        self.manifest_selections[spec["id"]] = {"path": manifest_key, "sha256": text_hash(content),
            "ordering": manifest["ordering"], "mode": mode, "offset": offset, "limit": limit, "selected_units": len(selected),
            "selected_manuscripts": len(manuscript_ids), "declared_manuscripts": len(entries), "excluded": excluded,
            "unit_policy": spec.get("unit_policy"),
            "declared_unit_exclusions": sum(len(items) for items in unit_policy.values()),
            "excluded_units_encountered": skipped}
        return selected

    def load_unit_policy(self, spec, manifest, manuscript_ids):
        if "unit_policy" not in spec:
            return {}
        if spec.get("unit", "subsection") != "subsection":
            raise ValueError("The pinned unit policy requires unit = 'subsection'; omit it for other units")
        path = (self.project / require_text(spec["unit_policy"], "source.unit_policy")).resolve()
        policy = json.loads(path.read_bytes().decode("utf-8"))
        check_keys(policy, {"format_version", "source_revision", "unit", "exclusions"}, "unit policy")
        if (type(policy.get("format_version")) is not int or policy["format_version"] != 1 or
            policy.get("source_revision") != manifest["source_revision"] or policy.get("unit") != "subsection"):
            raise ValueError("Unit policy format, source revision, or unit type differs from the manifest")
        if not isinstance(policy.get("exclusions"), list):
            raise ValueError("Unit policy requires an exclusions array")
        result = {}
        for entry in policy["exclusions"]:
            check_keys(entry, {"manuscript_id", "unit_index", "text_sha256", "reason", "category"}, "unit exclusion")
            paper = require_text(entry.get("manuscript_id"), "excluded unit manuscript_id")
            number = positive(entry.get("unit_index"), "excluded unit index", integer=True)
            for key in ("reason", "category"):
                require_text(entry.get(key), f"excluded unit {key}")
            sha = require_text(entry.get("text_sha256"), "excluded unit text_sha256")
            if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                raise ValueError("Unit exclusion needs a lowercase SHA-256 text hash")
            if paper not in manuscript_ids or number in result.setdefault(paper, {}):
                raise ValueError("Unit exclusions must identify distinct units in selected manuscripts")
            result[paper][number] = entry
        self.dependencies.add(path)
        return result

    def load_many(self, spec: dict[str, Any]) -> list[Source]:
        """Resolve automatic TeX units; explicit range and literal text inputs stay intact."""
        if "manifest" in spec:
            return self.load_manifest(spec)
        check_keys(spec, {"id", "mode", "text", "path", "ranges", "unit", "units", "max_chars",
                          "context", "context_max_chars", "repository_url"}, "source")
        options = {key: spec[key] for key in ("unit", "units", "max_chars", "context", "context_max_chars", "repository_url") if key in spec}
        automatic = spec.get("mode", "fragment") == "fragment" and "path" in spec and "ranges" not in spec
        if options and not automatic:
            raise ValueError("unit, units, max_chars, context, and repository_url require a fragment path without ranges")
        context = spec.get("context", "none")
        if not isinstance(context, str) or context not in {"none", "section_intro", "paper_intro"}:
            raise ValueError("source.context must be none, section_intro, or paper_intro")
        if "context_max_chars" in spec:
            positive(spec["context_max_chars"], "source.context_max_chars", integer=True)
            if context == "none":
                raise ValueError("context_max_chars requires section_intro or paper_intro context")
        repository = spec.get("repository_url")
        if repository is not None:
            parsed = urlsplit(require_text(repository, "source.repository_url"))
            if parsed.scheme != "https" or parsed.netloc != "github.com" or len(parsed.path.strip("/").split("/")) != 2 or parsed.query or parsed.fragment:
                raise ValueError("source.repository_url must be an HTTPS GitHub repository URL")
            repository = repository.rstrip("/")
        requested = spec.get("unit", "subsection")
        if not isinstance(requested, str) or requested not in {"subsection", "section", "file"}:
            raise ValueError("source.unit must be subsection, section, or file")
        if "max_chars" in spec:
            positive(spec["max_chars"], "source.max_chars", integer=True)
        base = self.load({key: value for key, value in spec.items() if key not in options})
        path = (self.project / spec["path"]).resolve() if "path" in spec else None
        if not automatic or requested == "file" or path.suffix != ".tex":
            if context != "none" or repository is not None:
                raise ValueError("context and repository_url require automatic TeX heading units")
            if "units" in spec or ("unit" in spec and requested != "file"):
                raise ValueError("Heading units require a TeX fragment path; units is unavailable with unit = 'file'")
            if "max_chars" in spec and len(base.text) > spec["max_chars"]:
                raise ValueError("Source exceeds max_chars; increase the limit or choose explicit ranges")
            return [base]
        if "units" in spec and (not isinstance(spec["units"], list) or not spec["units"] or
                                any(type(n) is not int or n < 1 for n in spec["units"]) or
                                len(set(spec["units"])) != len(spec["units"])):
            raise ValueError("source.units must be a nonempty list of distinct 1-based unit numbers")
        allowed = None
        if path.is_relative_to(self.source_root):
            records, _ = self._catalogue
            record = next(r for r in records if r["id"] == base.provenance["artifact_id"])
            allowed = {(self.source_root / p).resolve() for p in record["source_paths"]}
            # Tracked native paths may not escape the selected upstream manuscript.
            paper_root = self.source_root / "preprints" / record["name"]
            allowed = {p for p in allowed if p.is_relative_to(paper_root.resolve())}
        document = TexDocument(path, self.project, allowed, base.text.partition("\n")[2])
        units = document.units(requested)
        references = ReferenceIndex(document, self.source_root, repository, base.provenance.get("source_revision"))
        selected = spec.get("units", list(range(1, len(units) + 1)))
        if any(n > len(units) for n in selected):
            raise ValueError(f"source.units exceeds the {len(units)} available units in {spec['id']}")
        sources = []
        files = {**document.files(), **references.files}
        for number, unit in enumerate(units, 1):
            if number not in selected:
                continue
            text, blocks = document.excerpt(unit)
            focal_hash = text_hash(text)
            for block in blocks:
                if url := references.source_url((self.project / block["path"]).resolve(),
                                                 block["start_line"], block["end_line"]):
                    block["source_url"] = url
            focal_blocks = [dict(block) for block in blocks]
            introduction = document.context_unit(unit, context)
            context_blocks = []
            context_status = "disabled" if context == "none" else "unavailable_or_already_present"
            context_characters = 0
            if introduction:
                context_text, context_blocks = document.excerpt(introduction)
                for block in context_blocks:
                    if url := references.source_url((self.project / block["path"]).resolve(),
                                                     block["start_line"], block["end_line"]):
                        block["source_url"] = url
                context_characters = len(context_text)
                if "context_max_chars" in spec and context_characters > spec["context_max_chars"]:
                    context_status = "over_budget"
                    context_blocks = []
                    text = (f"Supporting introduction omitted: {context_characters} characters exceed "
                            f"context_max_chars={spec['context_max_chars']}. Do not assume its contents.\n\n"
                            "Focal passage:\n" + text)
                else:
                    context_status = "attached"
                    text = ("Supporting context (use for definitions and assumptions, not as the primary task):\n" +
                            context_text + "\n\nFocal passage:\n" + text)
                    blocks = [*blocks, *context_blocks]
            links = references.resolve(text)
            if not text.strip() or not any(b["end_line"] >= b["start_line"] for b in blocks):
                raise ValueError("Selected TeX document body contains no usable text")
            if "max_chars" in spec and len(text + render_links(links)) > spec["max_chars"]:
                raise ValueError(f"Unit {number} of {spec['id']} exceeds max_chars; increase the limit or select other units")
            selection = {"source_id": spec["id"], "requested_unit": requested, "unit_kind": unit["kind"],
                         "unit_index": number, "available_units": len(units), "heading_path": unit["heading_path"],
                         "heading_environments": unit.get("heading_environments", []),
                         "focal_text_sha256": focal_hash, "focal_blocks": focal_blocks,
                         "context_policy": context, "context_blocks": context_blocks,
                         "context_status": context_status, "available_context_characters": context_characters,
                         "context_max_chars": spec.get("context_max_chars"),
                         "characters": len(text), "reader": "literal_tex_with_static_includes",
                         "boundary_scope": "complete original lines; boundary lines may contain adjacent TeX",
                         "limitations": "Macros and conditionals are not executed; reference links do not supply their targets' content."}
            sources.append(Source(f"{spec['id']}::{number:04d}", "fragment", self.project, text, blocks, files,
                                  {**base.provenance, "selection": selection}, links))
        return sources

    def load(self, spec: dict[str, Any]) -> Source:
        check_keys(spec, {"id", "mode", "text", "path", "ranges"}, "source")
        require_text(spec.get("id"), "source id")
        mode = spec.get("mode", "fragment")
        if mode != "fragment":
            raise ValueError('Source mode must be "fragment"; supply source text or a native text file')
        files, blocks, chunks, provenance = {}, [], [], {"attribution": "user_supplied"}
        has_text = False
        if "ranges" in spec and "text" in spec:
            raise ValueError("ranges requires a fragment file path and cannot be used with literal text")
        if "ranges" in spec and (not isinstance(spec["ranges"], list) or not spec["ranges"]):
            raise ValueError("ranges must be a nonempty list of line-number pairs")
        if "text" in spec:
            if "path" in spec or not isinstance(spec["text"], str) or not spec["text"].strip():
                raise ValueError("Direct text must be a nonempty fragment without path")
            chunks.append(spec["text"])
            has_text = True
        elif "path" in spec:
            path = (self.project / require_text(spec["path"], "source path")).resolve()
            if path.is_relative_to(self.source_root):
                if self._catalogue is None:
                    self._catalogue = inventory(self.source_root)
                records, upstream = self._catalogue
                relative = path.relative_to(self.source_root)
                parts = relative.parts
                record = next((r for r in records if r["kind"] == "manuscript" and
                               len(parts) >= 2 and parts[:2] == ("preprints", r["name"])), None)
                if record is None or record["status"] != "current_catalogue":
                    raise ValueError("Only current-catalogue manuscripts are selected from the upstream tree")
                paths = [self.source_root / p for p in record["source_paths"]
                         if (self.source_root / p).resolve().is_relative_to(path) or (self.source_root / p).resolve() == path]
                provenance = {**upstream, "artifact_id": record["id"], "family_ids": record["family_ids"],
                              "status": record["status"]}
            else:
                if not path.is_file():
                    raise ValueError("External inputs must be local text fragment files")
                paths = [path]
            if len(paths) != 1:
                raise ValueError("Select one native text file for a fragment")
            for candidate in paths:
                resolved = candidate.resolve()
                if not resolved.is_relative_to(self.source_root) and provenance.get("artifact_id"):
                    raise ValueError("An upstream source symlink escapes the source root")
                if candidate.suffix not in SOURCE_SUFFIXES | {".txt", ".md"}:
                    raise ValueError(f"Unsupported native text format: {candidate}")
                content = candidate.read_bytes().decode("utf-8")
                lines = content.splitlines(keepends=True)
                key = str(candidate.relative_to(self.project)) if candidate.is_relative_to(self.project) else str(candidate)
                # Hash the same UTF-8 bytes used for the prompt, avoiding a second-read race.
                files[key] = {"path": key, "absolute_path": str(resolved), "sha256": text_hash(content), "lines": len(lines)}
                for pair in spec.get("ranges", [[1, len(lines)]]):
                    if not isinstance(pair, list) or len(pair) != 2 or any(type(n) is not int for n in pair):
                        raise ValueError("ranges must contain pairs of 1-based inclusive line numbers")
                    start, end = pair
                    if not 1 <= start <= end <= len(lines):
                        raise ValueError(f"Invalid fragment range: {pair}")
                    excerpt = "".join(lines[start - 1:end])
                    blocks.append({"path": key, "start_line": start, "end_line": end, "sha256": text_hash(excerpt)})
                    chunks.append(f"{key}:{start}-{end}\n{excerpt}")
                    has_text = has_text or bool(excerpt.strip())
        else:
            raise ValueError("A source needs text or path")
        if not has_text:
            raise ValueError("Selected fragment contains no non-whitespace text")
        return Source(spec["id"], mode, self.project, "\n\n".join(chunks), blocks, files, provenance)
