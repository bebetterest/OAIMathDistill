"""Link literal TeX references to native locations and supplied bibliography URLs.

This does not execute TeX, resolve bibliography macros, fetch linked documents,
or claim that a linked theorem's hypotheses have been supplied to a model.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re
from urllib.parse import quote, urlsplit

from .core import text_hash
from .tex import TOKEN, group, masked

INTERNAL = {"ref", "eqref", "pageref", "autoref", "cref", "Cref", "nameref",
            "vref", "Vref", "crefrange", "Crefrange"}
CITATIONS = {"cite", "citep", "citet", "citealp", "citealt", "citeauthor", "citeyear",
             "parencite", "Parencite", "textcite", "Textcite", "autocite", "footcite",
             "smartcite", "supercite", "fullcite", "nocite"}


def literal_commands(text):
    """Read literal arguments, including references nested in captions or text."""
    scan = masked(text)
    for token in TOKEN.finditer(scan):
        name = token[0][1:]
        if name not in INTERNAL | CITATIONS | {"label", "newlabel", "bibitem", "bibliography", "addbibresource",
                                               "input", "include", "subfile", "url", "href", "doi"}:
            continue
        position = token.end()
        try:
            if position < len(scan) and scan[position] == "*":
                position += 1
            while True:
                while position < len(scan) and scan[position].isspace():
                    position += 1
                if position >= len(scan) or scan[position] != "[":
                    break
                _, position = group(scan, position, "[")
            value, end = group(scan, position)
            if "#" not in value and "\\" not in value:
                yield name, value.strip(), token.start(), end
            if name in {"crefrange", "Crefrange"}:
                value, end = group(scan, end)
                if "#" not in value and "\\" not in value:
                    yield name, value.strip(), token.start(), end
        except ValueError:
            # A computed argument is unsupported, not a guessed target.
            continue


def clean_value(value):
    return re.sub(r"\s+", " ", value.replace(r"\_", "_").replace(r"\&", "&")).strip()


def supplied_urls(text, fields=None):
    fields = fields or {}
    urls = []
    for name, value, _, _ in literal_commands(text):
        if name in {"url", "href"}:
            urls.append(value)
        elif name == "doi":
            urls.append("https://doi.org/" + quote(value, safe="/():;._-"))
    if fields.get("url"):
        urls.append(clean_value(fields["url"]))
    doi = clean_value(fields.get("doi", ""))
    if re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        urls.append("https://doi.org/" + quote(doi, safe="/():;._-"))
    eprint = clean_value(fields.get("eprint", ""))
    if fields.get("archiveprefix", "").lower() == "arxiv" and re.fullmatch(r"(?:\d{4}\.\d{4,5}|[a-z-]+/\d{7})(?:v\d+)?", eprint, re.I):
        urls.append("https://arxiv.org/abs/" + eprint)
    valid = []
    for url in urls:
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme in {"http", "https"} and parsed.netloc and url not in valid:
            valid.append(url)
    return valid


def bib_entries(text):
    """Read brace-delimited BibTeX entries and literal fields, without evaluation."""
    # Percent escapes in bibliography URLs are data, not TeX comments.
    scan = text
    position = 0
    pattern = re.compile(r"@[A-Za-z]+\s*\{")
    while match := pattern.search(scan, position):
        start = match.start()
        try:
            body, end = group(scan, match.end() - 1)
        except ValueError:
            break
        position = end
        if re.match(r"@(comment|string|preamble)\b", match[0], re.I) or "," not in body:
            continue
        key, rest = body.split(",", 1)
        if not re.fullmatch(r"[^\s{}#,]+", key.strip()):
            continue
        fields, cursor = {}, 0
        field = re.compile(r"\s*,?\s*([A-Za-z][A-Za-z0-9_-]*)\s*=\s*")
        while found := field.match(rest, cursor):
            cursor = found.end()
            if cursor >= len(rest):
                break
            if rest[cursor] == "{":
                try:
                    value, cursor = group(rest, cursor)
                except ValueError:
                    break
            elif rest[cursor] == '"':
                ending = re.search(r'(?<!\\)"', rest[cursor + 1:])
                if ending is None:
                    break
                end_quote = cursor + 1 + ending.start()
                value, cursor = rest[cursor + 1:end_quote], end_quote + 1
            else:
                ending = rest.find(",", cursor)
                ending = len(rest) if ending < 0 else ending
                value, cursor = rest[cursor:ending].strip(), ending
            # Concatenated/computed fields remain in the raw entry only.
            if rest[cursor:].lstrip().startswith("#"):
                break
            fields[found[1].lower()] = value
        yield key.strip(), fields, start, end


class ReferenceIndex:
    def __init__(self, document, source_root: Path, repository_url=None, revision=None):
        self.document = document
        self.source_root = source_root.resolve()
        self.repository_url, self.revision = repository_url, revision
        self.labels, self.citations, self.label_stubs = defaultdict(list), defaultdict(list), defaultdict(list)
        self.files = {}
        bibliography_paths = set()
        pending = list(document.contents.items())
        visited = set(document.contents)
        for path, text in pending:
            commands = list(literal_commands(text))
            for name, value, start, end in commands:
                if name == "label":
                    self.labels[value].append(self.location(path, text, start, end))
                elif name == "newlabel":
                    self.label_stubs[value].append({**self.location(path, text, start, end),
                                                    "target_kind": "external_label_stub"})
                elif name in {"input", "include", "subfile"}:
                    # Bibliographies can be included inside an excluded environment
                    # or a braced formatting group. Index them without adding body text.
                    try:
                        target = document._resolve(value, path, name)
                    except ValueError:
                        continue
                    if target not in visited:
                        visited.add(target)
                        content = target.read_bytes().decode("utf-8")
                        pending.append((target, content))
                        key = document.key(target)
                        self.files[key] = {"path": key, "absolute_path": str(target),
                            "sha256": text_hash(content), "lines": len(content.splitlines())}
                elif name in {"bibliography", "addbibresource"}:
                    for relative in value.split(","):
                        relative = relative.strip()
                        if not relative or Path(relative).is_absolute():
                            continue
                        matches = set()
                        for parent in {path.parent, document.entry.parent}:
                            target = (parent / relative).resolve()
                            if not target.suffix:
                                target = target.with_suffix(".bib")
                            permitted = (target in document.allowed if document.allowed is not None else
                                         target.is_relative_to(document.entry.parent))
                            if permitted and target.is_file() and target.suffix == ".bib":
                                matches.add(target)
                        # Do not choose between ambiguous filesystem matches.
                        if len(matches) == 1:
                            bibliography_paths.update(matches)
            items = [(value, start, end) for name, value, start, end in commands if name == "bibitem"]
            for index, (key, start, end) in enumerate(items):
                stop = items[index + 1][1] if index + 1 < len(items) else len(text)
                closing = re.search(r"\\end\s*\{thebibliography\}", text[end:stop])
                if closing:
                    stop = end + closing.start()
                entry = text[start:stop].strip()
                self.citations[key].append({**self.location(path, text, start, stop),
                                           "entry": entry, "urls": supplied_urls(entry)})
        for path in sorted(bibliography_paths):
            text = path.read_bytes().decode("utf-8")
            key = document.key(path)
            self.files[key] = {"path": key, "absolute_path": str(path), "sha256": text_hash(text),
                               "lines": len(text.splitlines())}
            for key, fields, start, end in bib_entries(text):
                self.citations[key].append({**self.location(path, text, start, end),
                    "entry": text[start:end], "title": clean_value(fields.get("title", "")),
                    "year": clean_value(fields.get("year", "")), "urls": supplied_urls(text[start:end], fields)})

    def location(self, path, text, start, end):
        first = text.count("\n", 0, start) + 1
        last = text.count("\n", 0, max(start, end - 1)) + 1
        location = {"path": self.document.key(path), "start_line": first, "end_line": last}
        if url := self.source_url(path, first, last):
            location["source_url"] = url
        return location

    def source_url(self, path, first, last):
        if self.repository_url and self.revision and path.is_relative_to(self.source_root):
            relative = quote(path.relative_to(self.source_root).as_posix(), safe="/")
            return (f"{self.repository_url}/blob/{quote(self.revision, safe='')}/"
                    f"{relative}#L{first}-L{last}")
        return None

    def resolve(self, text):
        result, seen = [], set()
        for command, argument, _, _ in literal_commands(text):
            if command not in INTERNAL | CITATIONS:
                continue
            kind = "internal" if command in INTERNAL else "bibliographic"
            for key in argument.split(","):
                key = key.strip()
                if not key or key == "*" or (kind, key) in seen:
                    continue
                seen.add((kind, key))
                targets = (self.labels if kind == "internal" else self.citations).get(key, [])
                status = "resolved" if len(targets) == 1 else "ambiguous" if targets else "unresolved"
                if not targets and kind == "internal" and self.label_stubs.get(key):
                    targets, status = self.label_stubs[key], "external_label_only"
                result.append({"kind": kind, "key": key, "command": command,
                    "status": status,
                    "targets": targets})
        return result


def render_links(references):
    if not references:
        return ""
    lines = ["Reference links (linked content is not supplied or verified by these links):"]
    for ref in references:
        targets = []
        for target in ref["targets"]:
            location = target.get("source_url", f"{target['path']}:{target['start_line']}-{target['end_line']}")
            title = target.get("title", "")
            targets.append("; ".join(part for part in (title, location, *target.get("urls", [])) if part))
        lines.append(f"- {ref['kind']} {ref['key']} [{ref['status']}]: " + (" | ".join(targets) or "no literal target found"))
    return "\n\n" + "\n".join(lines)
