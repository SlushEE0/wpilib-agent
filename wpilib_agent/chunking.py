"""Deterministic source sections, not an AST or a compiler.

Java's brace-aware scanner masks comments and literals (including text blocks).
It associates Javadoc with declarations and recognizes nested classes/methods;
complex generated declarations and malformed source may use the labeled fallback.
Markdown/RST headings retain their ancestor context. All source lines survive.
"""

import hashlib
import re
from pathlib import PurePosixPath

INDEX_VERSION = "structure-1"
MAX_CHUNK_LINES = 120
FALLBACK_LINES = 60


def _masked_java(text):
    pattern = re.compile(r'"""[\s\S]*?"""|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|/\*[\s\S]*?\*/|//[^\n]*')
    return pattern.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)


def _java_sections(text, lines):
    masked = _masked_java(text)
    starts = [0]
    starts.extend(m.end() for m in re.finditer("\n", text))
    import bisect
    def line_at(offset):
        return bisect.bisect_right(starts, offset)
    stack, declarations, boundary = [], [], 0
    for match in re.finditer(r"[{};]", masked):
        token, position = match.group(), match.start()
        if token == "{":
            header = masked[boundary:position].strip()
            first = boundary + len(masked[boundary:position]) - len(masked[boundary:position].lstrip())
            class_match = re.search(r"\b(class|interface|enum|record)\s+(\w+)", header)
            method = re.search(r"\b([\w$]+)\s*\([^;{}]*\)\s*(?:throws\s+[\w.,\s]+)?$", header)
            symbol = None
            kind = None
            if class_match:
                symbol, kind = class_match.group(2), "java-class"
            elif method and method.group(1) not in {"if", "for", "while", "switch", "catch", "synchronized", "try"} and not re.search(r"\bnew\s+", header):
                symbol, kind = method.group(1), "java-method"
            parents = [item[0] for item in stack if item[0]]
            entry = [symbol, kind, line_at(first), line_at(position), parents, None]
            stack.append(entry)
            boundary = position + 1
        elif token == "}":
            if stack:
                entry = stack.pop()
                entry[-1] = line_at(position)
                if entry[0]:
                    declarations.append(entry)
            boundary = position + 1
        else:
            # At class scope, a semicolon can terminate an interface/abstract
            # method; initializer calls and statements are not declarations.
            if stack and stack[-1][1] == "java-class":
                header = masked[boundary:position].strip()
                method = re.search(r"\b([\w$]+)\s*\([^;{}]*\)\s*(?:throws\s+[\w.,\s]+)?$", header)
                if method and "=" not in header and not re.search(r"\b(?:new|return|throw)\b", header):
                    first = boundary + len(masked[boundary:position]) - len(masked[boundary:position].lstrip())
                    parents = [item[0] for item in stack if item[0]]
                    declarations.append([method.group(1), "java-method", line_at(first), line_at(position), parents, line_at(position)])
            boundary = position + 1
    # Associate leading Javadoc, including annotation lines, without consuming a
    # previous declaration. Offsets in the masked source intentionally skip docs.
    for entry in declarations:
        start = entry[2] - 1
        probe = start - 1
        while probe >= 0 and (not lines[probe].strip() or lines[probe].lstrip().startswith("@")):
            probe -= 1
        if probe >= 0 and lines[probe].rstrip().endswith("*/"):
            while probe >= 0 and "/**" not in lines[probe] and "/*" not in lines[probe]:
                probe -= 1
            if probe >= 0 and "/**" in lines[probe]:
                start = probe
        entry[2] = start + 1
    # Class bodies are partitioned rather than repeated as giant overlapping
    # chunks; methods receive the full enclosing symbol path as search context.
    sections = []
    for symbol, kind, start, opening, parents, end in declarations:
        if kind == "java-class":
            end = opening
        sections.append((start, end, ".".join(parents + [symbol]), kind))
    sections.sort(key=lambda item: (item[0], item[1]))
    # Nested methods (anonymous/local classes) have their own addressable section.
    return sections


def _doc_sections(lines, suffix):
    headings = []
    fence = None
    adornments = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if suffix in {".md", ".markdown"} and re.match(r"^(`{3,}|~{3,})", stripped):
            marker = stripped[0]
            fence = None if fence == marker else marker if fence is None else fence
            continue
        if fence:
            continue
        match = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if match:
            headings.append((index + 1, len(match.group(1)), match.group(2)))
        elif index + 1 < len(lines) and stripped and re.fullmatch(r"[=~^\-`:+*#\"]{3,}", lines[index + 1].strip()):
            underline = lines[index + 1].strip()
            if len(set(underline)) == 1 and len(underline) >= len(stripped):
                marker = underline[0]
                # RST adornments are document-local, in order of appearance.
                if suffix == ".rst":
                    if marker not in adornments:
                        adornments.append(marker)
                    level = adornments.index(marker) + 1
                else:
                    level = 1 if marker == "=" else 2
                headings.append((index + 1, level, stripped))
    if not headings:
        return []
    result, ancestors = [], []
    for number, (start, level, title) in enumerate(headings):
        while ancestors and ancestors[-1][0] >= level:
            ancestors.pop()
        ancestors.append((level, title))
        end = headings[number + 1][0] - 1 if number + 1 < len(headings) else len(lines)
        result.append((start, end, " > ".join(item[1] for item in ancestors), "documentation-section"))
    return result


def chunk_document(document_id, path, text):
    """Yield immutable chunks with exact source ranges and contextual index text."""
    lines = text.splitlines()
    suffix = PurePosixPath(path).suffix.lower()
    sections = _java_sections(text, lines) if suffix == ".java" else _doc_sections(lines, suffix) if suffix in {".md", ".markdown", ".rst"} else []
    occupied = set()
    spans = []
    for start, end, context, kind in sections:
        # A nested declaration wins its own lines without dropping outer lines.
        spans.append((start, end, context, kind))
        occupied.update(range(start, end + 1))
    gap_start = None
    for number in range(1, len(lines) + 2):
        if number <= len(lines) and number not in occupied:
            if gap_start is None:
                gap_start = number
        elif gap_start is not None:
            spans.append((gap_start, number - 1, path, "bounded-text-fallback"))
            gap_start = None
    for start, end, context, kind in sorted(spans):
        bound = FALLBACK_LINES if kind == "bounded-text-fallback" else MAX_CHUNK_LINES
        for first in range(start, end + 1, bound):
            last = min(end, first + bound - 1)
            body = "\n".join(lines[first - 1:last])
            identity = "\0".join((INDEX_VERSION, str(document_id), str(first), str(last), context, body))
            yield {"id": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
                   "document_id": document_id, "start_line": first, "end_line": last,
                   "section_start": first if kind == "bounded-text-fallback" else start,
                   "section_end": last if kind == "bounded-text-fallback" else end, "context": context,
                   "kind": kind, "text": body, "indexed_text": path + "\n" + context + "\n" + body}
