#!/usr/bin/env python3
"""Compare lexical/hybrid evidence recall on cached, version-pinned official sources.

No queries include expected paths or symbols. Scores measure retrieval relevance,
not whether an agent understood a contract or produced correct robot software.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from wpilib_agent.knowledge import KnowledgeStore

LIMITATIONS = [
    "Small public hand-written conceptual queries; no claim of statistical generality or blind evaluation.",
    "Expected paths and symbols are relevance labels, not proof of correctness or complete evidence.",
    "A hit requires matching official document path, library, exact version, and a declared symbol in returned context/text.",
    "Path-only recall is reported separately so a nearby chunk does not count as a symbol hit.",
    "Each expected document is one target; any listed symbol suffices, so this does not prove every contract was retrieved.",
    "Recall and reciprocal rank are over the top-k chunks, not all available documents; duplicate chunks do not add hits.",
    "Hybrid fallback to lexical is an unavailable comparison, never evidence of semantic quality.",
    "No index, model or source is downloaded here; pre-provision exact sources and the semantic index separately.",
]


def _has_symbol(text, symbols):
    return any(re.search(r"(?<![A-Za-z0-9_$])" + re.escape(symbol) + r"(?![A-Za-z0-9_$])", text)
               for symbol in symbols)


def score_results(case, results):
    targets = case["expected"]
    path_hits, symbol_hits, first_rank = set(), set(), None
    matches = []
    for rank, result in enumerate(results, 1):
        provenance = result.get("provenance", {})
        if str(provenance.get("library", "")).casefold() != case["library"].casefold() or provenance.get("version") != case["version"]:
            continue
        if not _official(provenance, case["library"]):
            continue
        text = result.get("text", "") + "\n" + str(result.get("structure", {}).get("context", ""))
        for index, target in enumerate(targets):
            if provenance.get("path") != target["path"]:
                continue
            path_hits.add(index)
            symbol_hit = _has_symbol(text, target["symbols"])
            if symbol_hit:
                symbol_hits.add(index)
                if first_rank is None:
                    first_rank = rank
            matches.append({"rank": rank, "target": index, "symbol_hit": symbol_hit,
                            "document_id": result.get("document_id"), "chunk_id": result.get("chunk_id"),
                            "start": result.get("start_line"), "end": result.get("end_line")})
    return {"expected_targets": len(targets), "path_hits": len(path_hits), "symbol_hits": len(symbol_hits),
            "path_recall_at_k": len(path_hits) / len(targets),
            "symbol_recall_at_k": len(symbol_hits) / len(targets),
            "reciprocal_rank": 1 / first_rank if first_rank else 0.0, "matches": matches}


def _official(metadata, library):
    if library.casefold() == "wpilib":
        return metadata.get("repo") == "wpilibsuite/allwpilib"
    if library.casefold() == "choreolib":
        url = urlsplit(metadata.get("url", ""))
        return url.scheme == "https" and url.hostname == "frcmaven.wpi.edu" and "sleipnirgroup" in url.path and "/choreo/" in url.path
    return False


def prerequisites(cache, cases):
    database = cache / "knowledge.sqlite3"
    if not database.is_file():
        return [{"error": "Official-source cache is missing", "database": str(database)}]
    missing = []
    try:
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
            for case in cases:
                for target in case["expected"]:
                    rows = db.execute(
                        "SELECT p.metadata,d.content FROM sources s JOIN snapshots p ON p.id=s.active_snapshot "
                        "JOIN documents d ON d.snapshot_id=p.id WHERE lower(p.library)=lower(?) AND p.version=? AND d.path=?",
                        (case["library"], case["version"], target["path"])).fetchall()
                    if not any(_official(json.loads(metadata), case["library"]) and _has_symbol(content, target["symbols"])
                               for metadata, content in rows):
                        missing.append({"case": case["id"], "library": case["library"], "version": case["version"],
                                        "path": target["path"], "symbols": target["symbols"],
                                        "error": "Expected official version/path/symbol is not present in an active cached snapshot"})
    except (sqlite3.Error, ValueError) as error:
        missing.append({"error": "Cache could not be inspected", "detail": str(error)})
    return missing


def evaluate(store, cases, modes, limit):
    runs, unavailable = [], []
    for case in cases:
        for mode in modes:
            # Expected paths/symbols are never supplied to retrieval, only the natural query and version scope.
            try:
                found = store.search(case["query"], library=case["library"], version=case["version"], limit=limit, mode=mode)
            except (ValueError, RuntimeError, sqlite3.Error) as error:
                unavailable.append({"case": case["id"], "mode": mode, "error": str(error)})
                continue
            diagnostics = found.get("retrieval", {})
            available = mode == "lexical" or (diagnostics.get("effective_mode") == "hybrid"
                                               and diagnostics.get("semantic", {}).get("available") is True)
            if not available:
                unavailable.append({"case": case["id"], "mode": mode, "error": "Hybrid prerequisites unavailable; do not interpret lexical fallback as a semantic comparison", "retrieval": diagnostics})
            runs.append({"case": case["id"], "query": case["query"], "library": case["library"],
                         "version": case["version"], "requested_mode": mode, "comparison_available": available,
                         "score": score_results(case, found.get("results", [])), "retrieval": diagnostics,
                         "results": found.get("results", [])})
    summary = {}
    for mode in modes:
        valid = [run for run in runs if run["requested_mode"] == mode and run["comparison_available"]]
        count = sum(run["score"]["expected_targets"] for run in valid)
        summary[mode] = {"scored_queries": len(valid), "total_queries": len(cases),
                         "complete": len(valid) == len(cases),
                         "path_recall_at_k": sum(run["score"]["path_hits"] for run in valid) / count if count else None,
                         "symbol_recall_at_k": sum(run["score"]["symbol_hits"] for run in valid) / count if count else None,
                         "mean_reciprocal_rank": sum(run["score"]["reciprocal_rank"] for run in valid) / len(valid) if valid else None}
    return {"status": "complete" if not unavailable else "missing prerequisites", "top_k": limit,
            "summary": summary, "unavailable": unavailable, "runs": runs, "limitations": LIMITATIONS}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=Path(os.environ.get("WPILIB_AGENT_CACHE", "~/.cache/wpilib-agent")))
    parser.add_argument("--cases", type=Path, default=ROOT / "evals/retrieval_cases.json")
    parser.add_argument("--case", action="append", dest="case_ids", help="Repeat to select case IDs")
    parser.add_argument("--mode", choices=["lexical", "hybrid"], action="append", help="Repeat for comparison; default both")
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--output", type=Path, help="Optional full JSON report; stdout always receives the same report")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 100:
        parser.error("--limit must be between 1 and 100")
    cases = json.loads(args.cases.read_text())
    if args.case_ids:
        unknown = set(args.case_ids) - {case["id"] for case in cases}
        if unknown:
            parser.error("Unknown cases: " + ", ".join(sorted(unknown)))
        cases = [case for case in cases if case["id"] in args.case_ids]
    if not cases:
        parser.error("No retrieval cases selected")
    cache = args.cache.expanduser().resolve()
    missing = prerequisites(cache, cases)
    if missing:
        report = {"status": "missing prerequisites", "unavailable": missing, "runs": [], "limitations": LIMITATIONS}
    else:
        report = evaluate(KnowledgeStore(cache), cases, list(dict.fromkeys(args.mode or ["lexical", "hybrid"])), args.limit)
    report["cache"] = str(cache)
    text = json.dumps(report, indent=2)
    if args.output:
        args.output.expanduser().write_text(text + "\n")
    print(text)
    return 0 if report["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
