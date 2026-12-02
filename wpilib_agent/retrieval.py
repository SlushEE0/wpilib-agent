"""Transactional structure index migration and version-scoped hybrid ranking."""

import os
import re
from contextlib import closing

from . import embeddings
from .chunking import INDEX_VERSION, chunk_document

STOP_WORDS = frozenset("a an and are as at be by can do does for from how i if in into is it its me my of on or our should that the their them then there these this to use using was we what when where which who why will with would you your not near".split())

MAX_LOCAL_FILES = 500
MAX_LOCAL_TOTAL_BYTES = 8 * 1024 * 1024
MAX_PROJECT_RESULTS = 3
MAX_NARRATIVE_RESULTS = 2
MAX_SCOPE_KINDS = 256


def normalize_coordinate(value):
    """Return a canonical ``group:artifact:version`` only for one exact artifact.

    Gradle selectors, ranges, substitutions and snapshots do not identify an
    immutable artifact; a manifest version is never substituted for an entry.
    """
    if isinstance(value, str):
        parts = value.split(":")
        if len(parts) != 3:
            return None
        value = dict(zip(("groupId", "artifactId", "version"), parts))
    if not isinstance(value, dict):
        return None
    group, artifact, version = (value.get(key) for key in ("groupId", "artifactId", "version"))
    if not all(isinstance(item, str) and item.strip() for item in (group, artifact, version)):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]+)*", group):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*", artifact) or ".." in artifact:
        return None
    if (not re.fullmatch(r"v?\d[A-Za-z0-9_.\-]*", version) or ".." in version
            or "snapshot" in version.casefold()):
        return None
    return group, artifact, version


def _artifact_kind(provenance):
    """Return the archive classifier regardless of metadata representation."""
    artifact = provenance.get("artifact_kind")
    if artifact in {"source", "javadoc"}:
        return artifact
    kind = provenance.get("kind")
    return kind if kind in {"source", "javadoc"} else None


def _is_archive(provenance):
    return (provenance.get("kind") == "archive" or provenance.get("artifact_kind") in {"source", "javadoc"}
            or provenance.get("kind") in {"source", "javadoc"})


def classify_source(provenance):
    """Classify one snapshot as ``api``, ``unverified`` or ``conceptual``.

    Classification is deliberately per snapshot: an approved artifact never
    lends authority to another snapshot that merely shares its labels.
    """
    provenance = provenance.get("provenance", provenance)
    role = provenance.get("role") or "narrative"
    authority = provenance.get("authority")
    kind = provenance.get("kind")
    artifact = _artifact_kind(provenance)
    trusted = authority in {"verified", "publisher"}
    coordinate = provenance.get("coordinate")
    coordinate_exact = coordinate is None or normalize_coordinate(coordinate) is not None
    api = (role in {"official_release", "vendor_coordinate"} and trusted and coordinate_exact
           and (kind == "repository" or artifact in {"source", "javadoc"}))
    if api:
        return "api"
    if kind in {"archive", "repository"} or artifact in {"source", "javadoc"}:
        return "unverified"
    return "conceptual"


def resolve_scope_kinds(sources):
    """Classify source identity; a version label alone is never API authority."""
    api, conceptual, vendor, unverified = False, False, False, False
    for source in sources:
        provenance = source.get("provenance", source)
        classification = classify_source(provenance)
        if classification == "api":
            api = True
            if (provenance.get("role") or "") == "vendor_coordinate":
                vendor = True
        elif classification == "unverified":
            unverified = True
            conceptual = True
        else:
            conceptual = True
    return {"api": api, "conceptual": conceptual, "vendor": vendor, "unverified": unverified,
            "semantics": "Exact API evidence requires a verified publisher artifact or an explicitly approved coordinate; narrative and unverified archives never prove API compatibility."}


def insert_document(db, document_id, path, content):
    for chunk in chunk_document(document_id, path, content):
        cursor = db.execute("INSERT INTO evidence_chunks(id,document_id,start_line,end_line,section_start,section_end,context,kind,text,indexed_text) "
                            "VALUES (:id,:document_id,:start_line,:end_line,:section_start,:section_end,:context,:kind,:text,:indexed_text)", chunk)
        db.execute("INSERT INTO evidence_fts(rowid,indexed_text) VALUES (?,?)", (cursor.lastrowid, chunk["indexed_text"]))


def initialize(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='index_state'").fetchone():
        current = db.execute("SELECT version FROM index_state WHERE id=1").fetchone()
        if current is not None and current[0] == INDEX_VERSION:
            return
    # DDL and rebuild share one explicit transaction. Any bad document leaves
    # the previous fixed-line index untouched and retryable on the next open.
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS index_state (id INTEGER PRIMARY KEY CHECK(id=1), version TEXT NOT NULL)")
        current = db.execute("SELECT version FROM index_state WHERE id=1").fetchone()
        if current is None or current[0] != INDEX_VERSION:
            db.execute("DROP TABLE IF EXISTS evidence_fts")
            db.execute("DROP TABLE IF EXISTS evidence_chunks")
            db.execute("CREATE TABLE evidence_chunks (id TEXT PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id), "
                       "start_line INTEGER NOT NULL,end_line INTEGER NOT NULL,section_start INTEGER NOT NULL,section_end INTEGER NOT NULL,"
                       "context TEXT NOT NULL,kind TEXT NOT NULL,text TEXT NOT NULL,indexed_text TEXT NOT NULL)")
            db.execute("CREATE INDEX evidence_document ON evidence_chunks(document_id)")
            db.execute("CREATE VIRTUAL TABLE evidence_fts USING fts5(indexed_text)")
            for document in db.execute("SELECT id,path,content FROM documents ORDER BY id"):
                insert_document(db, document["id"], document["path"], document["content"])
            db.execute("INSERT OR REPLACE INTO index_state VALUES (1,?)", (INDEX_VERSION,))
            db.execute("DROP TABLE IF EXISTS chunks")
        embeddings.initialize(db)


def _coordinate_clause(coordinate, params):
    """Match one normalized coordinate; ``_`` and ``%`` in coordinates stay literal."""
    if isinstance(coordinate, str):
        parts = coordinate.split(":")
        if len(parts) != 3:
            raise ValueError("Scope coordinate must be group:artifact:version")
        group, artifact, version = parts
    elif isinstance(coordinate, (list, tuple)) and len(coordinate) == 3:
        group, artifact, version = coordinate
    else:
        raise ValueError("Scope coordinate must be group:artifact:version")
    params.append(group + ":" + artifact + ":" + version)
    return "json_extract(p.metadata,'$.coordinate_key') = ?"


def _filters(library, version, path, scopes, language=None):
    clauses = ["s.active_snapshot=p.id"]
    params = []
    if library is not None:
        clauses.append("p.library=? COLLATE NOCASE")
        params.append(library)
    if version is not None:
        clauses.append("p.version=?")
        params.append(version)
    if path is not None:
        clauses.append("instr(d.path,?)>0")
        params.append(path)
    if language is not None:
        clauses.append(_language_clause(language))
    if scopes is not None:
        groups = []
        for scope in scopes:
            if not isinstance(scope, dict) or not isinstance(scope.get("library"), str):
                raise ValueError("Each scope must contain a library and optional exact version")
            group = "p.library=? COLLATE NOCASE"
            params.append(scope["library"])
            if scope.get("version") is not None:
                if not isinstance(scope["version"], str):
                    raise ValueError("Scope version must be a string or null (all versions)")
                group += " AND p.version=?"
                params.append(scope["version"])
            if scope.get("coordinate") is not None:
                if scope.get("coordinate_optional"):
                    group += (" AND (json_extract(p.metadata,'$.coordinate_key') IS NULL OR "
                              + _coordinate_clause(scope["coordinate"], params) + ")")
                else:
                    group += " AND " + _coordinate_clause(scope["coordinate"], params)
            if scope.get("authority") is not None:
                group += " AND " + _authority_clause(scope["authority"])
            groups.append("(" + group + ")")
        clauses.append("(" + " OR ".join(groups) + ")" if groups else "0")
    return " AND ".join(clauses), params


def _authority_clause(authority):
    """Filter snapshots by their own role and authority for one scope."""
    role = "COALESCE(json_extract(p.metadata,'$.role'),'')"
    trust = "COALESCE(json_extract(p.metadata,'$.authority'),'') IN ('verified','publisher')"
    kind = "COALESCE(json_extract(p.metadata,'$.kind'),'')"
    artifact = "COALESCE(json_extract(p.metadata,'$.artifact_kind'),'')"
    api = ("(" + role + " IN ('official_release','vendor_coordinate') AND " + trust + " AND ("
           + kind + "='repository' OR " + artifact + " IN ('source','javadoc')))")
    archive = "(" + kind + " IN ('archive','repository') OR " + artifact + " IN ('source','javadoc'))"
    if authority == "api":
        return api
    if authority == "unverified":
        return "(" + archive + " AND NOT " + api + ")"
    if authority == "conceptual":
        return "(NOT " + archive + ")"
    raise ValueError("Scope authority must be api, unverified or conceptual")


def _language_clause(language):
    """Restrict eligible candidates by source language before ranking."""
    java = "lower(d.path) GLOB '*.java'"
    cpp = "(" + " OR ".join("lower(d.path) GLOB '*.{}'".format(extension)
                            for extension in ("cpp", "cc", "cxx", "h", "hpp")) + ")"
    if language == "java":
        return java
    if language == "cpp":
        return cpp
    if language == "other":
        return "NOT (" + java + " OR " + cpp + ")"
    raise ValueError("Language filter must be java, cpp, or other")


def _terms(query):
    # Qualified identifiers retain their leaf symbol and natural questions use
    # OR terms, avoiding accidental all-word conjunctions. FTS syntax is quoted.
    return list(dict.fromkeys(token for token in re.findall(r"[A-Za-z0-9_]+", query)
                              if token.lower() not in STOP_WORDS and len(token) > 1))[:48]


def search(store, query, library=None, version=None, limit=8, path=None, mode="hybrid", scopes=None,
           language=None):
    if mode not in {"lexical", "semantic", "hybrid"}:
        raise ValueError("Retrieval mode must be lexical, semantic, or hybrid")
    if not isinstance(query, str):
        raise ValueError("Query must be text")
    if not 1 <= limit <= 100:
        raise ValueError("Search limit must be between 1 and 100")
    where, params = _filters(library, version, path, scopes, language)
    joined = " FROM evidence_chunks c JOIN documents d ON d.id=c.document_id JOIN snapshots p ON p.id=d.snapshot_id JOIN sources s ON s.id=p.source_id "
    terms = _terms(query)
    with closing(store._connect()) as db:
        db.execute("BEGIN")
        eligible = {row["id"]: dict(row) for row in db.execute(
            "SELECT c.id,c.document_id,c.start_line,c.end_line,c.section_start,c.section_end,c.context,c.kind,d.path" + joined + "WHERE " + where, params)}
        pool = max(limit * 8, 64)
        lexical = []
        if terms and mode != "semantic":
            expression = " OR ".join('"' + token + '"' for token in terms)
            lexical = [(row["id"], float(row["score"])) for row in db.execute(
                "SELECT c.id,bm25(evidence_fts) AS score FROM evidence_fts JOIN evidence_chunks c ON c.rowid=evidence_fts.rowid "
                "JOIN documents d ON d.id=c.document_id JOIN snapshots p ON p.id=d.snapshot_id JOIN sources s ON s.id=p.source_id "
                "WHERE evidence_fts MATCH ? AND " + where + " ORDER BY score,c.id LIMIT ?", [expression] + params + [pool])]
        semantic, semantic_info = ([], embeddings.status(db)) if mode == "lexical" else embeddings.rank(store, db, query, eligible, pool) if terms else ([], embeddings.status(db))
        # Reserve discovery candidates for Java contracts. Tests, vendored code and
        # duplicated generated pages otherwise crowd out the public API in Java tasks.
        # The full corpus remains searched; this is a second candidate channel.
        primary = {identity: item for identity, item in eligible.items()
                   if item["kind"] in {"java-class", "java-method"}
                   and "/test/" not in item["path"] and "/thirdparty/" not in item["path"]
                   and "Examples/" not in item["path"]}
        contracts = []
        if mode != "lexical" and semantic_info["available"] and primary and terms:
            contracts, _ = embeddings.rank(store, db, query, primary, 200)
        # Explicit downgrade applies even when semantic-only was requested;
        # preserve useful evidence instead of silently pretending to embed it.
        downgraded = mode != "lexical" and not semantic_info["available"]
        if downgraded and terms and mode == "semantic":
            expression = " OR ".join('"' + token + '"' for token in terms)
            lexical = [(row["id"], float(row["score"])) for row in db.execute(
                "SELECT c.id,bm25(evidence_fts) AS score FROM evidence_fts JOIN evidence_chunks c ON c.rowid=evidence_fts.rowid "
                "JOIN documents d ON d.id=c.document_id JOIN snapshots p ON p.id=d.snapshot_id JOIN sources s ON s.id=p.source_id "
                "WHERE evidence_fts MATCH ? AND " + where + " ORDER BY score,c.id LIMIT ?", [expression] + params + [pool])]
        fused, channels = {}, {}
        for name, ranking in (("lexical", lexical), ("semantic", semantic), ("contracts", contracts)):
            for rank, (identity, score) in enumerate(ranking, 1):
                fused[identity] = fused.get(identity, 0) + 1.0 / (60 + rank)
                channels.setdefault(identity, {})[name] = {"rank": rank, "score": score}
        ordered = sorted(fused, key=lambda item: (-fused[item], item))
        rerank_info = {"available": False, "message": "No configured local reranker"}
        if mode != "lexical" and semantic_info.get("reranker") and not downgraded:
            try:
                from .reranking import rank as rerank
                candidates = []
                for identity in ordered[:400]:
                    value = db.execute("SELECT indexed_text FROM evidence_chunks WHERE id=?", (identity,)).fetchone()
                    candidates.append((identity, value[0]))
                ranking = rerank(query, candidates, semantic_info["reranker"])
                ordered = [identity for identity, _ in ranking]
                for rank, (identity, score) in enumerate(ranking, 1):
                    channels[identity]["reranker"] = {"rank": rank, "score": score}
                rerank_info = {"available": True, "model": semantic_info["reranker"]["model"], "candidates": len(candidates)}
            except (ImportError, ValueError, OSError) as exc:
                rerank_info = {"available": False, "message": str(exc)}
        results, covered = [], {}
        for identity in ordered:
            chunk = eligible[identity]
            start, end = chunk["start_line"], chunk["end_line"]
            # Expand within the enclosing section, never beyond 160 lines.
            if chunk["section_end"] - chunk["section_start"] + 1 <= 160:
                start, end = chunk["section_start"], chunk["section_end"]
            else:
                start = max(chunk["section_start"], start - 16)
                end = min(chunk["section_end"], start + 159)
            ranges = covered.setdefault(chunk["document_id"], [])
            if any(start <= old_end and end >= old_start for old_start, old_end in ranges):
                continue
            ranges.append((start, end))
            row = db.execute("SELECT d.*,p.metadata,p.created_at,p.source_id,s.active_snapshot FROM documents d "
                             "JOIN snapshots p ON p.id=d.snapshot_id JOIN sources s ON s.id=p.source_id WHERE d.id=?", (chunk["document_id"],)).fetchone()
            lines = row["content"].splitlines()
            results.append({"document_id": chunk["document_id"], "chunk_id": identity, "start_line": start, "end_line": end,
                            "text": "\n".join(lines[start - 1:end]), "lines": store._lines(row["content"], start, end),
                            "provenance": store._provenance(row), "score": fused[identity],
                            "structure": {"kind": chunk["kind"], "context": chunk["context"],
                                          "accuracy": "brace-aware heuristic, not AST" if chunk["kind"].startswith("java") else "section headings" if chunk["kind"] == "documentation-section" else "bounded fallback"},
                            "retrieval": channels[identity]})
            if len(results) == limit:
                break
        active_count = db.execute("SELECT count(*) FROM sources WHERE active_snapshot IS NOT NULL").fetchone()[0]
    gaps = []
    if downgraded:
        gaps.append(semantic_info["message"])
    if semantic_info.get("reranker") and not rerank_info["available"] and mode != "lexical":
        gaps.append("Configured reranker unavailable: " + rerank_info["message"])
    if semantic_info.get("excluded_chunks"):
        gaps.append("{} chunks have no model vocabulary and remain lexical-only".format(semantic_info["excluded_chunks"]))
    if not active_count:
        message = "No knowledge indexed. Ingest official versioned sources before making API claims."
    elif not terms:
        message = "Query has no searchable terms."
    elif not results:
        message = "No matches in the selected active sources; this is a retrieval gap, not proof an API does not exist."
    else:
        message = "Evidence is source text, not a compile, runtime, or compatibility guarantee."
    return {"query": query, "results": results, "message": message,
            "retrieval": {"requested_mode": mode, "effective_mode": "lexical" if downgraded else mode,
                          "semantic": semantic_info, "gaps": gaps, "eligible_chunks": len(eligible),
                          "reranker": rerank_info,
                          "contract_candidates": len(contracts),
                          "context_limit_lines": 160,
                          "embedding_context": "Model token limits may truncate long chunks; returned source context is not truncated to embedding length",
                          "fusion": "reciprocal-rank (k=60)" if mode == "hybrid" and not downgraded else None,
                          "scope_semantics": "Scopes OR together and intersect explicit filters; null version means all versions; coordinate is normalized group:artifact:version; scope authority filters each snapshot by its own role and authority; empty scopes means none"}}