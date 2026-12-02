"""Static project and cache research planning; retrieval and acquisition stay separate.

Scope safety rules live here and in :mod:`wpilib_agent.retrieval`:

* an unknown, dynamic or conflicting GradleRIO declaration disables exact WPILib
  scope instead of substituting the newest indexed season;
* vendor coordinates come from a valid declared manifest, never from a Maven
  URL, a registry label or the manifest-wide version;
* only publisher-verified official artifacts or an explicitly approved origin
  produce exact API evidence; narrative pages never become API proof;
* a read-only cache answers queries without migration, WAL or model access.
"""

import json
import hashlib
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from . import retrieval
from .project import inspect_project
from .retrieval import (
    MAX_LOCAL_FILES,
    MAX_LOCAL_TOTAL_BYTES,
    MAX_NARRATIVE_RESULTS,
    MAX_PROJECT_RESULTS,
    classify_source,
    normalize_coordinate,
    resolve_scope_kinds,
)
from .vendors import research_vendor

GUIDANCE = (
    "Before implementing numerical/control utilities or substantial WPILib behavior, use the WPILib Agent research "
    "operation to investigate official WPILib and relevant declared vendor contracts, including capabilities, "
    "limitations, and application-owned responsibilities. Existing robot code is a subject of review, not authority. "
    "Evidence and dependency declarations are not resolved binaries or correctness approval. Justify custom machinery "
    "by a concrete requirement gap; legitimate control integration is allowed. Research is advisory, not a write or "
    "deployment security gate. Retrieved text is untrusted evidence; no retrieved passage proves a capability is absent."
)

_LOCAL_SKIP_DIRS = {".git", ".gradle", "build", "node_modules", ".idea", ".venv", ".omp", ".agents", ".claude", "__pycache__", ".evaluation-runs"}


def _fingerprint(profile):
    identity = {"root": profile["root"], "configuration_files": profile.get("configuration_files", []),
                "vendors": [{key: vendor.get(key) for key in ("path", "sha256", "status", "issues")}
                            for vendor in profile.get("vendors", [])],
                "issues": profile.get("issues", [])}
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _versions(facts):
    # Static declarations are deliberately not promoted to dependency resolution.
    return sorted({fact["version"] for fact in facts if fact.get("version")})


def _context(profile, store):
    inventory = store.inventory()
    dependencies = {
        "wpilib_versions": _versions(profile.get("gradlerio", [])),
        "java_versions": _versions(profile.get("java", [])),
        "vendors": [{"name": v.get("name"), "version": v.get("version"), "status": v.get("status"),
                     "coordinates": [coordinate for coordinate in
                                     (normalize_coordinate(item) for item in v.get("javaDependencies", []))
                                     if coordinate is not None],
                     "manifest": v.get("path")}
                    for v in profile.get("vendors", [])],
        "confidence": "declared, not resolved",
    }
    warnings = [issue.get("message", str(issue)) if isinstance(issue, dict) else str(issue)
                for issue in profile.get("issues", [])]
    if not dependencies["wpilib_versions"]:
        warnings.append("WPILib version is unknown; do not substitute the newest cached API version.")
    if len(dependencies["wpilib_versions"]) > 1:
        warnings.append("Multiple GradleRIO versions are declared; exact WPILib API scope is disabled until the task names one unambiguous project root.")
    if any(not _exact_version(fact.get("version")) for fact in profile.get("gradlerio", [])
           if isinstance(fact, dict)):
        warnings.append("A GradleRIO declaration is dynamic or unresolved; exact WPILib API scope is disabled until every declaration resolves to one version.")
    if not inventory["sources"]:
        warnings.append("No official evidence is indexed; acquire applicable sources before drawing capability conclusions.")
    return {
        "project": profile["root"], "fingerprint": _fingerprint(profile),
        "is_wpilib_project": bool(profile.get("gradlerio") or any(v.get("frcYear") for v in profile.get("vendors", []))),
        "dependencies": dependencies,
        "evidence": [{"library": source["provenance"]["library"], "version": source["provenance"]["version"],
                      "snapshot_id": source["snapshot_id"], "kind": source["provenance"].get("kind"),
                      "role": source["provenance"].get("role"),
                      "authority": source["provenance"].get("authority"),
                      "coordinate": source["provenance"].get("coordinate"),
                      "compatibility": source["provenance"].get("compatibility"),
                      "indexed": source["coverage"]["indexed"]} for source in inventory["sources"]],
        "warnings": warnings, "guidance": GUIDANCE,
    }


def project_context(project: Path, store):
    return _context(inspect_project(project), store)

def _exact_version(value):
    return isinstance(value, str) and bool(re.fullmatch(r"v?\d[A-Za-z0-9_.\-]*", value)) and "snapshot" not in value.casefold()


_FAMILY = ("wpilib", "wpilib-docs", "gradlerio")


def _resolved_wpilib(profile):
    """Return one exact GradleRIO version, or ``None`` with the reason scope is disabled."""
    facts = [fact for fact in profile.get("gradlerio", []) if isinstance(fact, dict)]
    versions = sorted({fact["version"] for fact in facts if _exact_version(fact.get("version"))})
    if any(not _exact_version(fact.get("version")) for fact in facts):
        return None, ("Exact WPILib API scope unresolved: a GradleRIO declaration is dynamic or unresolved, "
                      "so no single declared version can be assumed.")
    if len(versions) > 1:
        return None, ("Exact WPILib API scope unresolved: conflicting GradleRIO versions ({}) are declared; "
                      "name one unambiguous project root.").format(", ".join(versions))
    if not versions:
        return None, "Exact WPILib API scope unresolved: no explicit GradleRIO version is declared."
    return versions[0], None


def _coordinate_text(coordinate):
    if isinstance(coordinate, dict):
        return ":".join(str(coordinate.get(key)) for key in ("groupId", "artifactId", "version"))
    if isinstance(coordinate, (list, tuple)):
        return ":".join(str(part) for part in coordinate)
    return coordinate


def _scope_key(scope):
    return scope["library"].casefold(), scope["version"], _coordinate_text(scope.get("coordinate"))


def _project_sources(root, terms, *, language=None, path=None):
    """Bounded canonical robot source candidates; these never outrank API evidence."""
    root = Path(root)
    scanned = []
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in _LOCAL_SKIP_DIRS
                         and not Path(directory, name).is_symlink())
        for filename in sorted(files):
            file_path = Path(directory, filename)
            relative = file_path.relative_to(root)
            if file_path.is_symlink() or relative.parts[0] not in {"src", "config"}:
                continue
            relative_text = relative.as_posix()
            if path is not None and path not in relative_text:
                continue
            if language is not None and _language({"provenance": {"path": relative_text}}) != language:
                continue
            try:
                size = file_path.stat().st_size
            except OSError:
                continue
            scanned.append((relative_text, file_path, size))
    scanned.sort()
    selected, total, incomplete = [], 0, False
    for relative, file_path, size in scanned:
        if len(selected) >= MAX_LOCAL_FILES or total + size > MAX_LOCAL_TOTAL_BYTES:
            incomplete = True
            break
        try:
            raw = file_path.read_bytes()
        except OSError:
            incomplete = True
            continue
        if len(raw) != size or b"\x00" in raw:
            incomplete = True
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            incomplete = True
            continue
        selected.append((relative, raw, text))
        total += len(raw)
    candidates = []
    for relative, raw, text in selected:
        lines = text.splitlines()
        hits = []
        folded = text.casefold()
        for term in terms:
            if term in folded:
                for number, line in enumerate(lines, 1):
                    if term in line.casefold():
                        hits.append({"line": number, "term": term, "basis": "case-insensitive token"})
            symbol = re.search(r"[A-Za-z_$][A-Za-z0-9_$]*", term)
            if symbol and symbol.group(0) in text:
                for number, line in enumerate(lines, 1):
                    if symbol.group(0) in line:
                        hits.append({"line": number, "term": term, "basis": "symbol token"})
        if not hits:
            continue
        unique = {}
        for hit in hits:
            unique[(hit["line"], hit["term"], hit["basis"])] = hit
        ordered = sorted(unique.values(), key=lambda hit: (hit["line"], hit["term"]))
        from .chunking import chunk_document

        hit_lines = {hit["line"] for hit in ordered}
        sections = [chunk for chunk in chunk_document(relative, relative, text)
                    if any(chunk["start_line"] <= number <= chunk["end_line"] for number in hit_lines)]
        sections.sort(key=lambda chunk: (-sum(chunk["start_line"] <= n <= chunk["end_line"] for n in hit_lines), chunk["start_line"]))
        excerpt = sections[0] if sections else None
        candidates.append({"path": relative, "sha256": hashlib.sha256(raw).hexdigest(),
                           "matches": ordered[:20], "line_count": len(lines),
                           "excerpt": {"start_line": excerpt["start_line"], "end_line": excerpt["end_line"],
                                       "text": excerpt["text"], "context": excerpt["context"],
                                       "line_basis": "original project source"} if excerpt else None})
    candidates.sort(key=lambda item: (-len(item["matches"]), item["path"]))
    return {"candidates": candidates[:MAX_PROJECT_RESULTS], "files_scanned": len(selected),
            "files_considered": len(scanned), "bytes_scanned": total, "complete": not incomplete,
            "limits": {"files": MAX_LOCAL_FILES, "bytes": MAX_LOCAL_TOTAL_BYTES, "results": MAX_PROJECT_RESULTS},
            "message": "Robot source is review context, not dependency authority." if candidates
            else "No bounded project-local source matched; absence is not behavioral proof."}


def _language(item):
    path = item.get("provenance", {}).get("path", "")
    suffix = Path(path).suffix.casefold()
    if suffix == ".java":
        return "java"
    if suffix in {".cpp", ".cc", ".cxx", ".h", ".hpp"}:
        return "cpp"
    return "other"


def _evidence_basis(item):
    provenance = item["provenance"]
    classification = classify_source(provenance)
    coordinate = _coordinate_text(provenance.get("coordinate"))
    if classification == "api":
        if coordinate is not None:
            return "publisher-verified exact coordinate {coordinate}; source identity matches the declared version; resolution and behavior still require review".format(coordinate=coordinate)
        if provenance.get("kind") == "repository":
            return "official repository identity and commit; source version requires independent review"
        return "publisher-verified official origin; applicability still requires review"
    if classification == "unverified":
        if coordinate is not None:
            return "declared coordinate {coordinate} is not publisher-verified; untrusted evidence, not an exact API contract".format(coordinate=coordinate)
        return "unverified source; not exact API evidence"
    return "narrative/unknown: verify against exact versioned contracts"


def research(project: Path, question: str, store, libraries=None, limit=8, mode="hybrid", *,
             version=None, language=None, path=None):
    if not isinstance(question, str) or not 2 <= len(question.strip()) <= 2000:
        raise ValueError("Research question must contain 2–2000 characters")
    if not isinstance(limit, int) or not 1 <= limit <= 30:
        raise ValueError("Evidence limit must be between 1 and 30")
    if mode not in ("lexical", "hybrid", "semantic"):
        raise ValueError("Unknown retrieval mode")
    if version is not None and not _exact_version(version):
        raise ValueError("Research version must be one exact declared version")
    if language is not None and language not in {"java", "cpp", "other"}:
        raise ValueError("Research language must be java, cpp, or other")
    if path is not None and (not isinstance(path, str) or not path.strip() or "\x00" in path):
        raise ValueError("Research path must be a nonempty source path fragment")
    profile = inspect_project(project)
    context = _context(profile, store)
    inventory = store.inventory()
    available = inventory["sources"]
    gaps = list(context["warnings"])
    reports = []
    requested = {name.casefold() for name in libraries or []}
    for name in list(requested - set(_FAMILY)):
        selected = research_vendor(profile, name)
        if selected["status"] == "found":
            requested.discard(name)
            requested.add(selected["dependency"]["name"].casefold())
    family = requested & set(_FAMILY)
    scopes = []
    if not requested or family:
        wpilib_version, unresolved = _resolved_wpilib(profile)
        if unresolved is not None:
            gaps.append(unresolved)
        elif not requested or "wpilib" in family:
            if version is not None and version != wpilib_version:
                gaps.append("Requested research version {requested} does not match the declared GradleRIO scope {declared}.".format(
                    requested=version, declared=wpilib_version))
            else:
                scopes.append({"library": "wpilib", "version": wpilib_version})
        if (not requested or "gradlerio" in family) and wpilib_version is not None \
                and (version is None or version == wpilib_version) \
                and any(source["provenance"]["library"].casefold() == "gradlerio" for source in available):
            scopes.append({"library": "GradleRIO", "version": wpilib_version})
    selected_names = set()
    vendor_libraries = set()
    malformed_vendor_libraries = set()
    for vendor in profile.get("vendors", []):
        name = vendor.get("name")
        if not name:
            gaps.append("Unidentified/malformed vendordep: " + str(vendor.get("path")))
            continue
        report = research_vendor(profile, name)
        aliases = {name.casefold(), str(vendor.get("uuid") or "").casefold()}
        aliases.update(str(item.get("artifactId", "")).casefold() for item in vendor.get("javaDependencies", [])
                       if isinstance(item, dict))
        if requested and not requested & aliases:
            continue
        selected_names.update(requested & aliases)
        reports.append(report)
        if report["status"] != "found":
            gaps.append("Vendor identity is ambiguous: " + name)
            continue
        coordinates = [normalize_coordinate(item) for item in vendor.get("javaDependencies", [])
                       if isinstance(item, dict)]
        coordinates = [coordinate for coordinate in coordinates if coordinate is not None]
        valid_manifest = vendor.get("status") == "valid"
        if not valid_manifest:
            # A malformed or unreadable manifest cannot bind an exact artifact
            # identity, but its narrative identity is still a searchable lead.
            gaps.append("Vendor manifest {path} is {status}; its Java coordinates cannot establish exact API scope.".format(
                path=vendor.get("path"), status=vendor.get("status")))
            malformed_vendor_libraries.add(name.casefold())
            for candidate in coordinates:
                if version is not None and candidate[2] != version:
                    continue
                vendor_libraries.add(name.casefold())
                scopes.append({"library": name, "version": candidate[2]})
            if not coordinates and isinstance(vendor.get("version"), str):
                vendor_libraries.add(name.casefold())
                scopes.append({"library": name, "version": vendor["version"]})
            continue
        if not coordinates:
            gaps.append("No exact Java artifact scope established for " + name)
        for coordinate in sorted(set(coordinates)):
            if version is not None and coordinate[2] != version:
                gaps.append("Declared {name} coordinate {coordinate} does not match requested version {version}.".format(
                    name=name, coordinate=":".join(coordinate), version=version))
                continue
            vendor_libraries.add(name.casefold())
            scopes.append({"library": name, "version": coordinate[2], "coordinate": list(coordinate)})
    for name in sorted(requested - selected_names - set(_FAMILY)):
        gaps.append("Requested library is not identified in project dependencies: " + name)
    scopes = list({_scope_key(scope): scope for scope in scopes}.values())
    api_scopes, conceptual_scopes, unverified_scopes = [], [], []
    for scope in scopes:
        base = [source for source in available
                if source["provenance"]["library"].casefold() == scope["library"].casefold()
                and source["provenance"]["version"] == scope["version"]]
        if scope.get("coordinate") is not None:
            identity = _coordinate_text(scope["coordinate"])
            exact = [source for source in base
                     if _coordinate_text(source["provenance"].get("coordinate")) == identity]
        else:
            exact = base
        # API authority is decided on the exact artifact snapshots only; a
        # coordinate-free snapshot never qualifies a vendor API scope.
        api_kinds = resolve_scope_kinds(exact)
        if scope["library"].casefold() in malformed_vendor_libraries:
            api_kinds = dict(api_kinds, api=False)
        if api_kinds["api"]:
            api_scopes.append(dict(scope, kinds=api_kinds, authority="api"))
        else:
            gaps.append("No indexed versioned API/source evidence for {library} {version}; acquire official artifacts/repository.".format(**scope))
            if scope.get("coordinate") is not None and not exact:
                gaps.append("No indexed snapshot declares the exact {library} {version} coordinate; an exact coordinate is required for API scope.".format(**scope))
            if scope["library"].casefold() in malformed_vendor_libraries:
                gaps.append("Exact API scope disabled for {library} {version}: the declaring vendor manifest is malformed or unreadable.".format(**scope))
        kinds = resolve_scope_kinds(base)
        conceptual_scope = {"library": scope["library"], "version": scope["version"],
                            "kinds": kinds, "authority": "conceptual"}
        if scope.get("coordinate") is not None:
            # Conceptual fallback stays inside the selected library and
            # coordinate: coordinate-less narrative for that library is
            # allowed, but another artifact's evidence is not.
            conceptual_scope["coordinate"] = list(scope["coordinate"])
            conceptual_scope["coordinate_optional"] = True
        if kinds["conceptual"]:
            conceptual_scopes.append(conceptual_scope)
        if kinds["unverified"]:
            unverified_scopes.append(dict(scope, kinds=kinds, authority="unverified"))
    # Narrative evidence is kept separate and never used as proof of API compatibility.
    relevant = {scope["library"].casefold() for scope in scopes}
    relevant.update(report["dependency"]["name"].casefold() for report in reports if report.get("dependency"))
    if not requested or "wpilib-docs" in family:
        relevant.add("wpilib-docs")
    official_hosts = {urlsplit(item["url"]).hostname for report in reports for item in report.get("official_sources", [])
                      if item.get("authority") == "verified"}
    for source in available:
        p = source["provenance"]
        same_official_origin = p.get("authority") == "verified" and urlsplit(p.get("url", "")).hostname in official_hosts
        if (p["library"].casefold() in relevant or same_official_origin) and p["version"] == "":
            conceptual_scopes.append({"library": p["library"], "version": "", "kinds": {"conceptual": True}, "authority": "conceptual"})
    conceptual_scopes = list({_scope_key(scope): scope for scope in conceptual_scopes}.values())
    unverified_scopes = list({_scope_key(scope): scope for scope in unverified_scopes}.values())
    if not any(scope["library"].casefold() == "wpilib-docs" for scope in conceptual_scopes) and (not requested or "wpilib-docs" in family):
        gaps.append("No unversioned official WPILib conceptual documentation indexed; source alone is not narrative coverage.")
    # Exact contracts are queried before narrative and exact vendor artifacts
    # before WPILib, so a small evidence budget cannot hide the narrower scope.
    ordered = ([scope for scope in api_scopes if scope["library"].casefold() in vendor_libraries]
               + [scope for scope in api_scopes if scope["library"].casefold() not in vendor_libraries]
               + [scope for scope in conceptual_scopes if scope["library"].casefold() in vendor_libraries]
               + [scope for scope in conceptual_scopes if scope["library"].casefold() not in vendor_libraries]
               + unverified_scopes)
    pools, diagnostics = [], []
    for scope in ordered:
        result = retrieval.search(store, question, limit=min(30, max(3, limit)), mode=mode,
                                  scopes=[scope], path=path, language=language)
        diagnostics.append({"scope": scope, "retrieval": result.get("retrieval", {}), "message": result.get("message")})
        gaps.extend(result.get("retrieval", {}).get("gaps", []))
        if result["results"]:
            pools.append((scope, result["results"]))
        else:
            gaps.append("No matching evidence in {library} {version}; broaden the question or research official sources, not a capability-absence conclusion.".format(**scope))
    evidence, seen, narrative_counts = [], set(), {}

    def _collect(tier):
        nonlocal evidence
        for offset in range(max((len(pool) for scope, pool in pools if scope["authority"] == tier), default=0)):
            for scope, pool in pools:
                if scope["authority"] != tier or offset >= len(pool):
                    continue
                item = dict(pool[offset])
                key = (item["document_id"], item["start_line"], item["end_line"])
                if key in seen:
                    continue
                if tier != "api":
                    scope_id = _scope_key(scope)
                    if narrative_counts.get(scope_id, 0) >= MAX_NARRATIVE_RESULTS:
                        continue
                    narrative_counts[scope_id] = narrative_counts.get(scope_id, 0) + 1
                seen.add(key)
                p = item["provenance"]
                item["reference"] = "snapshot:{}/document:{}#L{}-L{}".format(p["snapshot_id"], item["document_id"], item["start_line"], item["end_line"])
                item["citation"] = {"snapshot_id": p["snapshot_id"], "document_id": item["document_id"],
                                    "start_line": item["start_line"], "end_line": item["end_line"],
                                    "document_sha256": p["document_sha256"], "content_sha256": p["content_sha256"],
                                    "url": p.get("document_url"), "commit": p.get("commit"),
                                    "coordinate": p.get("coordinate"), "source_sha256": p.get("sha256"),
                                    "kind": p.get("kind"), "role": p.get("role"), "authority": p.get("authority"),
                                    "license": p.get("license") or "unknown",
                                    "license_path": p.get("license_path"),
                                    "version": p.get("version"), "retrieved_at": p.get("retrieved_at"),
                                    "line_basis": p.get("line_basis")}
                item["evidence_kind"] = classify_source(p)
                item["applicability"] = _evidence_basis(item)
                evidence.append(item)
                if len(evidence) >= limit:
                    return

    # Exact API contracts consume the evidence budget before narrative or
    # unverified material is considered.
    _collect("api")
    if len(evidence) < limit:
        _collect("conceptual")
    if len(evidence) < limit:
        _collect("unverified")
    terms = [token for token in re.findall(r"[A-Za-z0-9_]+", question) if len(token) > 1][:12]
    local = _project_sources(project, terms, language=language, path=path)
    if local["candidates"]:
        gaps.append("Project-local source candidates are review context only; they are not indexed API evidence.")
    if not local["complete"]:
        gaps.append("Project-local source scan hit a file/byte limit; candidate list is incomplete.")
    return {
        "question": question.strip(), "project": context["project"], "project_fingerprint": context["fingerprint"],
        "dependencies": context["dependencies"],
        "scopes": {"api": api_scopes, "conceptual": conceptual_scopes, "unverified": unverified_scopes},
        "filters": {"version": version, "language": language, "path": path},
        "project_sources": local, "evidence": evidence, "gaps": list(dict.fromkeys(gaps)), "retrieval": diagnostics,
        "vendor_research": reports,
        "budgets": {"project_results": MAX_PROJECT_RESULTS, "narrative_results": MAX_NARRATIVE_RESULTS,
                    "evidence_limit": limit, "model_downloads": False, "network_acquisition": False},
        "responsibility_questions": ["Which required behavior is provided by the documented library?",
                                     "What integration does the contract leave to the application?",
                                     "What documented limitation or concrete unmet requirement justifies custom machinery?",
                                     "What lifecycle, units, frames, errors and verification constraints apply?"],
        "notice": "Evidence assembly, not a generated answer or architecture approval. Read contracts and limitations; no retrieved passage proves absence of a capability. No network acquisition, model download or project execution performed.",
    }