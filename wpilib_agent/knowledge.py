"""Versioned, non-executing source ingestion and line-aware evidence retrieval.

Repository snapshots include every decodable text file, not an extension allowlist.
No downloaded file is extracted to disk or executed. SQLite commits only after a
complete download, archive validation, and inventory reconciliation have succeeded.
"""

import hashlib
import http.client
import io
import json
import re
import sqlite3
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from contextlib import closing
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Optional

from . import embeddings, retrieval


def _role(kind, authority):
    if authority == "verified" or (kind == "archive" and authority == "publisher"):
        return "official_release"
    if kind == "archive":
        return "unverified"
    return "narrative"


MAX_DOWNLOAD_BYTES = 256 * 1024 * 1024
MAX_API_BYTES = 32 * 1024 * 1024
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
MAX_EXPANDED_BYTES = 1024 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 200000
NETWORK_TIMEOUT = 20
DOWNLOAD_DEADLINE = 180


class KnowledgeError(ValueError):
    """An ingestion/retrieval operation could not complete safely."""


def _https(url):
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
            raise ValueError("only HTTPS URLs without embedded credentials are supported")
        if parts.fragment:
            raise ValueError("URL fragments do not identify downloadable content")
        # Accessing .port validates malformed port syntax; HTTPS defaults to 443.
        _origin_parts(parts)
        return parts
    except ValueError as exc:
        raise KnowledgeError("Invalid source URL {!r}: {}".format(url, exc)) from exc


def _origin_parts(parts):
    if hasattr(parts, "hostname"):
        return ((parts.hostname or "").casefold(), parts.port or 443)
    return (str(parts[0]).casefold(), int(parts[1] or 443))


def _mapping_origin(value):
    if isinstance(value, tuple) and len(value) == 2:
        return _origin_parts(value)
    if isinstance(value, str):
        parts = urllib.parse.urlsplit(value if "://" in value else "https://" + value)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment:
            raise KnowledgeError("Redirect mapping origins must be HTTPS host origins")
        _origin_parts(parts)
        return _origin_parts(parts)
    raise KnowledgeError("Redirect mapping origins must be HTTPS host origins")


def normalize_https_origin(value):
    """Normalize an HTTPS origin for explicit publisher approval."""
    parts = _https(value)
    if parts.path not in ("", "/") or parts.query:
        raise KnowledgeError("Approved origin must contain only scheme, host and optional port")
    host, port = _origin_parts(parts)
    return "https://{}{}".format(host, "" if port == 443 else ":{}".format(port))


_OFFICIAL_MIRROR_ORIGINS = {
    (("github.com", 443), ("codeload.github.com", 443)),
    (("api.github.com", 443), ("github.com", 443)),
}


def repository_release_verified(repo, ref, library, version):
    """Whether an exact official source release identity supports API authority."""
    official = {
        "wpilibsuite/allwpilib": "wpilib",
        "wpilibsuite/gradlerio": "gradlerio",
    }
    expected_library = official.get(str(repo).casefold())
    return bool(expected_library and str(library).casefold() == expected_library
                and isinstance(version, str)
                and re.fullmatch(r"\d{4}\.\d+\.\d+(?:[-.][A-Za-z0-9.-]+)?", version)
                and ref == "refs/tags/v" + version)


def _reviewed_publisher_archive(url, coordinate):
    """Recognize reviewed FRC Maven repository paths for exact coordinates."""
    if isinstance(coordinate, dict):
        coordinate = tuple(coordinate.get(field) for field in ("groupId", "artifactId", "version"))
    if not isinstance(coordinate, (list, tuple)) or len(coordinate) != 3:
        return False
    try:
        parts = _https(url)
    except KnowledgeError:
        return False
    host, port = _origin_parts(parts)
    group, artifact, version = coordinate
    # These paths are reviewed publisher repositories; same-host paths and
    # public Maven mirrors remain unverified unless explicitly approved.
    repository = None
    if (host, port, group, artifact) == ("frcmaven.wpi.edu", 443, "choreo", "ChoreoLib-java"):
        repository = "artifactory/sleipnirgroup-mvn-release"
    elif (host, port, group) == ("frcmaven.wpi.edu", 443, "org.littletonrobotics.akit"):
        repository = "artifactory/littletonrobotics-mvn-release"
    if repository is None:
        return False
    group_path = group.replace(".", "/")
    filename_prefix = artifact + "-" + version + "-"
    repositories = (repository, "artifactory/api/download/" + repository.removeprefix("artifactory/"))
    for repo_path in repositories:
        prefix = "/".join((repo_path, group_path, artifact, version, filename_prefix))
        if parts.path.startswith("/" + prefix) and parts.path[len(prefix) + 1:] in {"sources.jar", "javadoc.jar"}:
            return True
    return False


class _HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_origins=None):
        normalized = {}
        for source, targets in (allowed_origins or {}).items():
            source_origin = _mapping_origin(source)
            if isinstance(targets, str):
                targets = (targets,)
            normalized[source_origin] = {_mapping_origin(target) for target in targets}
        self.allowed_origins = normalized

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = _https(newurl)
        source = urllib.parse.urlsplit(req.full_url)
        source_origin = _origin_parts(source)
        target_origin = _origin_parts(target)
        if source_origin[1] != target_origin[1]:
            raise KnowledgeError("HTTPS redirect changed effective port: {} -> {}".format(req.full_url, newurl))
        mapped = (source_origin, target_origin) in _OFFICIAL_MIRROR_ORIGINS
        approved = target_origin in self.allowed_origins.get(source_origin, ())
        if source_origin != target_origin and not mapped and not approved:
            raise KnowledgeError("Cross-origin redirect denied: {} -> {}".format(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)




def _download(url, max_bytes=MAX_DOWNLOAD_BYTES, *, allowed_origins=None):
    """Download bytes with HTTPS-only redirects and byte/socket/wall-time limits.

    This function is the network boundary; tests replace it with local fixtures.
    ``allowed_origins`` is an explicit CLI-approved source-host to mirror-host
    mapping; credentials and unapproved cross-origin redirects are denied.
    """
    _https(url)
    request = urllib.request.Request(url, headers={
        "User-Agent": "wpilib-agent/1", "Accept-Encoding": "identity",
        "Accept": "application/vnd.github+json" if url.startswith("https://api.github.com/") else "*/*",
    })
    deadline = time.monotonic() + DOWNLOAD_DEADLINE
    try:
        opener = urllib.request.build_opener(_HTTPSRedirect(allowed_origins))
        with opener.open(request, timeout=NETWORK_TIMEOUT) as response:
            _https(response.geturl())
            length = response.headers.get("Content-Length")
            expected = int(length) if length is not None else None
            if expected is not None and (expected < 0 or expected > max_bytes):
                raise KnowledgeError("Download exceeds {} bytes: {}".format(max_bytes, url))
            content = bytearray()
            while True:
                if time.monotonic() >= deadline:
                    raise KnowledgeError("Download deadline exceeded: " + url)
                block = response.read1(min(65536, max_bytes + 1 - len(content)))
                if time.monotonic() >= deadline:
                    raise KnowledgeError("Download deadline exceeded: " + url)
                if not block:
                    break
                content.extend(block)
                if len(content) > max_bytes:
                    raise KnowledgeError("Download exceeds {} bytes: {}".format(max_bytes, url))
            if expected is not None and len(content) != expected:
                raise KnowledgeError("Incomplete download: " + url)
            return bytes(content)
    except KnowledgeError:
        raise
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException) as exc:
        raise KnowledgeError("Download failed for {}: {}".format(url, exc)) from exc


def _api(url, allowed_origins=None):
    try:
        data = json.loads(_download(url, max_bytes=MAX_API_BYTES) if allowed_origins is None else _download(url, max_bytes=MAX_API_BYTES, allowed_origins=allowed_origins))
    except (ValueError, UnicodeError) as exc:
        raise KnowledgeError("Invalid GitHub JSON response: " + url) from exc
    if not isinstance(data, dict):
        raise KnowledgeError("Expected GitHub object response: " + url)
    return data


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _safe_path(name):
    # Check raw components: PurePosixPath normalizes away '.' and empty entries.
    if not isinstance(name, str) or not name or "\x00" in name or "\\" in name:
        raise KnowledgeError("Unsafe archive path: {!r}".format(name))
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise KnowledgeError("Unsafe archive path: {!r}".format(name))
    if any(part in (".", "..") for part in name.rstrip("/").split("/")):
        raise KnowledgeError("Unsafe archive path: {!r}".format(name))
    return str(PurePosixPath(name))


def _text(raw):
    if b"\x00" in raw:
        return None
    try:
        result = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    if any(ord(c) < 32 and c not in "\n\r\t\f" for c in result):
        return None
    return result


class _HTMLText(HTMLParser):
    """Static visible text plus explicit links; scripts/styles are not evidence."""

    _BLOCKS = {"p", "div", "section", "article", "header", "footer", "main", "nav",
               "br", "li", "ul", "ol", "pre", "tr", "table", "h1", "h2", "h3",
               "h4", "h5", "h6", "blockquote", "dl", "dt", "dd"}

    def __init__(self, url):
        super().__init__(convert_charrefs=True)
        self.url = url
        self.parts = []
        self.links = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "template"):
            self.hidden.append(tag)
        if self.hidden:
            return
        if tag in self._BLOCKS:
            self.parts.append("\n")
        values = dict(attrs)
        if tag == "a" and values.get("href"):
            link = urllib.parse.urljoin(self.url, values["href"])
            if urllib.parse.urlsplit(link).scheme in ("https", "http") and link not in self.links:
                self.links.append(link)
        if tag == "img" and values.get("alt"):
            self.parts.append(values["alt"])

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def rendered(self):
        lines = [line.rstrip() for line in "".join(self.parts).splitlines()]
        text = "\n".join(lines).strip()
        if self.links:
            text += "\n\nLinks:\n" + "\n".join(self.links)
        return text


def _render(text, path, url):
    if PurePosixPath(path).suffix.lower() in (".html", ".htm") or re.match(
            r"\s*(?:<!doctype\s+html|<html\b)", text, re.I):
        parser = _HTMLText(url)
        parser.feed(text)
        parser.close()
        return parser.rendered(), "html"
    return text, "text"


def _generated(path, text):
    """Report included generated candidates, never claim build outputs were generated."""
    return (any(part.lower() in ("generated", "gen", "generated-src")
                for part in PurePosixPath(path).parts)
            or bool(re.search(r"(?:auto[- ]?generated|generated (?:file|code)|do not edit)",
                              text[:2048], re.I)))


def _coverage():
    return {"entries": 0, "indexed": 0, "indexed_bytes": 0,
            "skipped": {"binary_or_non_utf8": 0, "oversize": 0, "submodule": 0,
                        "symlink": 0, "git_lfs_pointer": 0},
            "gaps": [], "generated_candidates_included": 0,
            "indexed_by_top_level": {}, "indexed_by_suffix": {}, "skipped_count": 0,
            "policy": "All UTF-8 text, including source, tests, examples, build files and licenses; "
                      "generated candidates included. No builds, submodule recursion or LFS fetching."}


def _skip(coverage, path, reason):
    coverage["skipped"][reason] += 1
    coverage["skipped_count"] += 1
    coverage["gaps"].append({"path": path, "reason": reason})


class KnowledgeStore:
    def __init__(self, cache: Path, *, read_only: bool = False):
        self.cache = Path(cache).expanduser()
        self.read_only = read_only
        if not read_only:
            self.cache.mkdir(parents=True, exist_ok=True)
        self.database = self.cache / "knowledge.sqlite3"
        self._semantic_encoder = None
        self._semantic_identity = None
        if read_only:
            try:
                with closing(self._connect()) as db:
                    indexed = db.execute("SELECT version FROM index_state WHERE id=1").fetchone()
                    if indexed is None or indexed[0] != retrieval.INDEX_VERSION:
                        raise KnowledgeError("Evidence refresh required; run an explicit sync command")
            except sqlite3.Error as exc:
                raise KnowledgeError("Evidence cache missing or uninitialized; run an explicit sync command") from exc
            return
        with closing(self._connect()) as db:
            current = db.execute("SELECT 1 FROM sqlite_master WHERE name='sources'").fetchone()
            if current:
                retrieval.initialize(db)
                return
            try:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS sources (
                        id INTEGER PRIMARY KEY, identity TEXT UNIQUE NOT NULL,
                        active_snapshot INTEGER
                    );
                    CREATE TABLE IF NOT EXISTS snapshots (
                        id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id),
                        fingerprint TEXT NOT NULL, metadata TEXT NOT NULL,
                        library TEXT NOT NULL, version TEXT NOT NULL,
                        coverage TEXT NOT NULL, created_at TEXT NOT NULL,
                        UNIQUE(source_id, fingerprint)
                    );
                    CREATE TABLE IF NOT EXISTS documents (
                        id INTEGER PRIMARY KEY, snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
                        path TEXT NOT NULL, url TEXT NOT NULL, kind TEXT NOT NULL,
                        sha256 TEXT NOT NULL, text_sha256 TEXT NOT NULL,
                        content TEXT NOT NULL, raw BLOB NOT NULL, line_count INTEGER NOT NULL,
                        UNIQUE(snapshot_id, path)
                    );
                    CREATE INDEX IF NOT EXISTS documents_snapshot ON documents(snapshot_id);
                """)
                retrieval.initialize(db)
            except sqlite3.Error as exc:
                raise KnowledgeError("Knowledge database requires SQLite FTS5: " + str(exc)) from exc

    def _connect(self):
        db = (sqlite3.connect(self.database.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
              if self.read_only else sqlite3.connect(str(self.database), timeout=30))
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def _archive(self, payload, base_url, repo_tree=None, strip_root=False):
        coverage = _coverage()
        docs = []
        if len(payload) > MAX_DOWNLOAD_BYTES:
            raise KnowledgeError("Archive exceeds compressed size limit")
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                members = archive.infolist()
                if len(members) > MAX_ARCHIVE_ENTRIES:
                    raise KnowledgeError("Archive entry count exceeds limit")
                if sum(m.file_size for m in members) > MAX_EXPANDED_BYTES:
                    raise KnowledgeError("Archive expanded size exceeds limit")
                paths = {}
                roots = set()
                for member in members:
                    path = _safe_path(member.filename)
                    roots.add(path.split("/", 1)[0])
                    if path in paths:
                        raise KnowledgeError("Duplicate archive path: " + path)
                    mode = (member.external_attr >> 16) & 0xFFFF
                    if stat.S_ISLNK(mode):
                        relative = path.split("/", 1)[1] if strip_root and "/" in path else path
                        if repo_tree is None or repo_tree.get(relative, {}).get("mode") != "120000":
                            raise KnowledgeError("Archive links are not supported: " + path)
                    elif stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                        raise KnowledgeError("Archive special files are not supported: " + path)
                    if member.flag_bits & 1:
                        raise KnowledgeError("Encrypted archive entry: " + path)
                    paths[path] = member
                if strip_root and len(roots) != 1:
                    raise KnowledgeError("GitHub archive must have one root directory")
                actual = {}
                for path, member in paths.items():
                    if member.is_dir():
                        continue
                    if strip_root:
                        if "/" not in path:
                            raise KnowledgeError("File outside GitHub archive root")
                        path = path.split("/", 1)[1]
                    actual[path] = member
                tree = repo_tree or {}
                for path, entry in tree.items():
                    if entry.get("type") == "commit":
                        coverage["entries"] += 1
                        _skip(coverage, path, "submodule")
                    elif entry.get("mode") == "120000":
                        coverage["entries"] += 1
                        _skip(coverage, path, "symlink")
                if repo_tree is not None:
                    expected = {p for p, e in tree.items() if e.get("type") == "blob"
                                and e.get("mode") != "120000"}
                    present = {p for p in actual if p not in tree or tree[p].get("mode") != "120000"}
                    if expected != present:
                        raise KnowledgeError("Archive does not match complete Git tree (missing {}, extra {})".format(
                            len(expected - present), len(present - expected)))
                for path, member in sorted(actual.items()):
                    entry = tree.get(path, {})
                    if entry.get("mode") == "120000":
                        continue
                    coverage["entries"] += 1
                    if member.file_size > MAX_DOCUMENT_BYTES:
                        _skip(coverage, path, "oversize")
                        continue
                    with archive.open(member) as stream:
                        raw = stream.read(MAX_DOCUMENT_BYTES + 1)
                    if len(raw) != member.file_size or len(raw) > MAX_DOCUMENT_BYTES:
                        raise KnowledgeError("Archive entry size mismatch: " + path)
                    if entry.get("sha") and re.fullmatch(r"[0-9a-f]{40}", entry["sha"]):
                        git_sha = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\x00" + raw).hexdigest()
                        if git_sha != entry["sha"]:
                            raise KnowledgeError("Git blob hash mismatch: " + path)
                    text = _text(raw)
                    if text is None:
                        _skip(coverage, path, "binary_or_non_utf8")
                        continue
                    if text.startswith("version https://git-lfs.github.com/spec/v1\n"):
                        _skip(coverage, path, "git_lfs_pointer")
                        continue
                    url = base_url + urllib.parse.quote(path, safe="/")
                    content, kind = _render(text, path, url)
                    docs.append({"path": path, "url": url, "kind": kind,
                                 "raw": raw, "content": content})
                    coverage["indexed"] += 1
                    coverage["indexed_bytes"] += len(raw)
                    coverage["generated_candidates_included"] += int(_generated(path, text))
                    top_level = path.split("/", 1)[0] if "/" in path else "(root)"
                    suffix = PurePosixPath(path).suffix.lower() or "(none)"
                    for key, value in (("indexed_by_top_level", top_level), ("indexed_by_suffix", suffix)):
                        counts = coverage[key]
                        counts[value] = counts.get(value, 0) + 1
        except KnowledgeError:
            raise
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError, ValueError, zlib.error) as exc:
            raise KnowledgeError("Invalid or unsupported ZIP archive (expected source/Javadoc JAR ZIP, "
                                 "not an HTML repository login/UI page): " + str(exc)) from exc
        if not docs:
            raise KnowledgeError("Archive contained no indexable UTF-8 text; coverage: " + json.dumps(coverage))
        return docs, coverage

    def _store(self, identity, metadata, docs, coverage):
        identity_json = json.dumps(identity, sort_keys=True)
        metadata_json = json.dumps(metadata, sort_keys=True)
        fingerprint = _hash(metadata_json.encode("utf-8"))
        with closing(self._connect()) as db:
            try:
                with db:
                    db.execute("INSERT OR IGNORE INTO sources(identity) VALUES (?)", (identity_json,))
                    source = db.execute("SELECT * FROM sources WHERE identity=?", (identity_json,)).fetchone()
                    existing = db.execute("SELECT id FROM snapshots WHERE source_id=? AND fingerprint=?",
                                          (source["id"], fingerprint)).fetchone()
                    if existing is not None:
                        snapshot_id = existing["id"]
                        unchanged = source["active_snapshot"] == snapshot_id
                    else:
                        unchanged = False
                        cursor = db.execute(
                            "INSERT INTO snapshots(source_id,fingerprint,metadata,library,version,coverage,created_at) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (source["id"], fingerprint, metadata_json, metadata["library"], metadata["version"],
                             json.dumps(coverage), datetime.now(timezone.utc).isoformat()))
                        snapshot_id = cursor.lastrowid
                        for doc in docs:
                            lines = doc["content"].splitlines()
                            cursor = db.execute(
                                "INSERT INTO documents(snapshot_id,path,url,kind,sha256,text_sha256,content,raw,line_count) "
                                "VALUES (?,?,?,?,?,?,?,?,?)",
                                (snapshot_id, doc["path"], doc["url"], doc["kind"], _hash(doc["raw"]),
                                 _hash(doc["content"].encode("utf-8")), doc["content"], doc["raw"], len(lines)))
                            retrieval.insert_document(db, cursor.lastrowid, doc["path"], doc["content"])
                    db.execute("UPDATE sources SET active_snapshot=? WHERE id=?", (snapshot_id, source["id"]))
            except sqlite3.Error as exc:
                raise KnowledgeError("Index update failed; previous snapshot preserved: " + str(exc)) from exc
        return {"source_id": source["id"], "snapshot_id": snapshot_id,
                "unchanged": unchanged, "provenance": metadata, "coverage": coverage}

    def sync_repo(self, repo: str, ref: str, library: str, version: str,
                  compatibility: str = "unknown", *, authority: str = "unknown", allowed_origins=None) -> dict:
        self._writable()
        if authority not in {"unknown", "verified"}:
            raise KnowledgeError("Repository authority must be unknown or verified")
        if authority == "verified" and not repository_release_verified(repo, ref, library, version):
            raise KnowledgeError("Verified repository authority requires its official library and exact matching release tag")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or any(
                part in (".", "..") for part in repo.split("/")):
            raise KnowledgeError("Repository must be a GitHub owner/repo identifier")
        if not isinstance(ref, str) or not ref.strip() or any(ord(c) < 32 for c in ref):
            raise KnowledgeError("An explicit nonempty GitHub ref is required")
        api_base = "https://api.github.com/repos/" + repo
        resolved = _api(api_base + "/commits/" + urllib.parse.quote(ref, safe=""), allowed_origins)
        commit = resolved.get("sha", "")
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
            raise KnowledgeError("GitHub ref did not resolve to an immutable commit: " + ref)
        commit = commit.lower()
        tree_response = _api(api_base + "/git/trees/" + commit + "?recursive=1", allowed_origins)
        if tree_response.get("truncated") is not False or not isinstance(tree_response.get("tree"), list):
            raise KnowledgeError("GitHub tree is incomplete; refusing partial repository coverage")
        tree = {}
        for entry in tree_response["tree"]:
            if not isinstance(entry, dict) or "path" not in entry or entry.get("type") not in ("tree", "blob", "commit"):
                raise KnowledgeError("Invalid GitHub tree entry")
            path = _safe_path(entry["path"])
            if path in tree:
                raise KnowledgeError("Duplicate GitHub tree path: " + path)
            tree[path] = entry
        archive_url = "https://codeload.github.com/{}/zip/{}".format(repo, commit)
        payload = _download(archive_url) if allowed_origins is None else _download(archive_url, allowed_origins=allowed_origins)
        docs, coverage = self._archive(payload, "https://github.com/{}/blob/{}/".format(repo, commit),
                                       repo_tree=tree, strip_root=True)
        coverage["git_tree_entries"] = len(tree)
        metadata = {"library": library, "version": version, "compatibility": compatibility,
                    "repo": repo, "ref": ref, "commit": commit, "url": archive_url,
                    "sha256": _hash(payload), "kind": "repository",
                    "authority": authority, "role": _role("repository", authority)}
        return self._store({"kind": "repository", "repo": repo, "ref": ref,
                            "library": library, "version": version}, metadata, docs, coverage)

    def sync_wpilib(self, version: str, docs_ref: Optional[str] = None) -> dict:
        if not re.fullmatch(r"\d{4}\.\d+\.\d+(?:[-.][A-Za-z0-9.-]+)?", version):
            raise KnowledgeError("WPILib version must be an exact release version, for example 2026.2.1")
        code = self.sync_repo("wpilibsuite/allwpilib", "refs/tags/v" + version,
                              "wpilib", version, compatibility="exact source version", authority="verified")
        result = {"wpilib": code, "docs": None,
                  "docs_status": "Not synced: supply an explicit docs ref; no season branch is assumed."}
        if docs_ref is not None:
            result["docs"] = self.sync_repo("wpilibsuite/wpilib-docs", docs_ref,
                                            "wpilib-docs", "", compatibility="unknown")
            result["docs_status"] = "Separately sourced docs; compatibility with WPILib is unknown."
        return result

    def ingest_url(self, url: str, library: str, version: str = "",
                   compatibility: str = "unknown", *, authority: str = "unknown", allowed_origins=None) -> dict:
        self._writable()
        if authority not in {"unknown", "verified", "publisher"}:
            raise KnowledgeError("URL authority must be unknown, verified or publisher")
        parts = _https(url)
        raw = (_download(url, max_bytes=MAX_DOCUMENT_BYTES) if allowed_origins is None
               else _download(url, max_bytes=MAX_DOCUMENT_BYTES, allowed_origins=allowed_origins))
        if len(raw) > MAX_DOCUMENT_BYTES:
            raise KnowledgeError("Document exceeds size limit: " + url)
        text = _text(raw)
        if text is None:
            raise KnowledgeError("URL is not supported UTF-8 text: " + url)
        path = parts.path.lstrip("/") or "index.html"
        content, kind = _render(text, path, url)
        coverage = _coverage()
        coverage.update(entries=1, indexed=1, indexed_bytes=len(raw))
        metadata = {"library": library, "version": version, "compatibility": compatibility,
                    "ref": None, "commit": None, "url": url, "sha256": _hash(raw), "kind": "url",
                    "authority": authority, "role": _role("url", authority)}
        return self._store({"kind": "url", "url": url, "library": library, "version": version},
                           metadata, [{"path": path, "url": url, "kind": kind,
                                       "raw": raw, "content": content}], coverage)

    def ingest_archive(self, url: str, library: str, version: str, kind: str = "source",
                       coordinate=None, *, authority: str = "unknown", allowed_origins=None) -> dict:
        self._writable()
        _https(url)
        if authority not in {"unknown", "verified", "publisher"}:
            raise KnowledgeError("Archive authority must be unknown, verified or publisher")
        if not version:
            raise KnowledgeError("Archive ingestion requires an exact declared artifact version")
        payload = _download(url) if allowed_origins is None else _download(url, allowed_origins=allowed_origins)
        docs, coverage = self._archive(payload, url + "!/")
        metadata = {"library": library, "version": version, "compatibility": "unknown",
                    "ref": None, "commit": None, "url": url, "sha256": _hash(payload), "kind": "archive",
                    "artifact_kind": kind, "authority": authority, "role": _role("archive", authority),
                    "version_evidence": "Caller-declared artifact version; URL and content hash identify exact snapshot. "
                                        "This is not a resolved dependency or robot compatibility claim."}
        if coordinate is not None:
            normalized = retrieval.normalize_coordinate(coordinate)
            if normalized is None:
                raise KnowledgeError("Artifact coordinate must be one exact groupId:artifactId:version")
            metadata["coordinate"] = dict(zip(("groupId", "artifactId", "version"), normalized))
            metadata["coordinate_key"] = ":".join(normalized)
            if normalized[2] != version:
                raise KnowledgeError("Coordinate version must equal the declared artifact version")
            if authority == "unknown" and _reviewed_publisher_archive(url, normalized):
                authority = "publisher"
                metadata["authority"] = authority
                metadata["role"] = _role("archive", authority)
        result = self._store({"kind": "archive", "url": url, "library": library,
                              "version": version, "artifact_kind": kind}, metadata, docs, coverage)
        result["provenance"]["kind"] = kind
        return result

    @staticmethod
    def _provenance(row):
        metadata = json.loads(row["metadata"])
        result = dict(metadata, source_id=row["source_id"], snapshot_id=row["snapshot_id"],
                      document_id=row["id"], path=row["path"], document_url=row["url"],
                      document_kind=row["kind"], document_sha256=row["sha256"],
                      content_sha256=_hash(row["content"].encode("utf-8")),
                      text_sha256=row["text_sha256"], retrieved_at=row["created_at"],
                      line_basis="stored rendered text" if row["kind"] == "html" else "stored source text")
        result["kind"] = metadata.get("artifact_kind", metadata.get("kind"))
        return result

    @staticmethod
    def _lines(content, start, end):
        return [{"number": start + i, "text": text}
                for i, text in enumerate(content.splitlines()[start - 1:end])]

    def _writable(self):
        if self.read_only:
            raise KnowledgeError("Read-only evidence store cannot acquire or migrate sources")

    def inventory(self) -> dict:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT s.id AS source_id,p.* FROM sources s JOIN snapshots p ON p.id=s.active_snapshot "
                "ORDER BY s.id").fetchall()
            total_snapshots = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        sources = [{"source_id": r["source_id"], "snapshot_id": r["id"],
                    "provenance": json.loads(r["metadata"]), "coverage": json.loads(r["coverage"]),
                    "retrieved_at": r["created_at"]} for r in rows]
        return {"cache": str(self.cache), "sources": sources, "source_count": len(sources),
                "snapshot_count": total_snapshots,
                "document_count": sum(s["coverage"]["indexed"] for s in sources),
                "message": "Knowledge snapshots available; skipped coverage is explicit per source." if sources
                else "No knowledge indexed. Sync an exact WPILib version, repository ref, or official source URL."}

    def search(self, query: str, library: Optional[str] = None, version: Optional[str] = None,
               limit: int = 8, path: Optional[str] = None, mode: str = "hybrid", scopes=None) -> dict:
        try:
            return retrieval.search(self, query, library, version, limit, path, mode, scopes)
        except ValueError as exc:
            raise KnowledgeError(str(exc)) from exc

    def build_embeddings(self, model="sentence-transformers/all-MiniLM-L6-v2", revision=None,
                         encoder=None, batch_size=128, reranker_model=None):
        self._writable()
        try:
            return embeddings.build(self, model, revision, encoder, batch_size, reranker_model)
        except embeddings.SemanticUnavailable as exc:
            raise KnowledgeError(str(exc)) from exc

    def embedding_status(self) -> dict:
        if self.read_only:
            return {"available": False, "state": "disabled",
                    "message": "Read-only queries never load or acquire local models"}
        with closing(self._connect()) as db:
            return embeddings.status(db)

    def read(self, document_id: int, start: int = 1, end: int = 100) -> dict:
        if (not isinstance(start, int) or not isinstance(end, int) or isinstance(start, bool)
                or isinstance(end, bool) or start < 1 or end < start or end - start >= 2000):
            raise KnowledgeError("Read requires a positive inclusive range of at most 2000 lines")
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT d.*,p.metadata,p.created_at,p.source_id FROM documents d "
                "JOIN snapshots p ON p.id=d.snapshot_id WHERE d.id=?", (document_id,)).fetchone()
        if row is None:
            raise KnowledgeError("Unknown knowledge document id: " + str(document_id))
        lines = row["content"].splitlines()
        selected = lines[start - 1:end]
        return {"document_id": row["id"], "start_line": start,
                "end_line": min(end, len(lines)) if selected else None, "total_lines": len(lines),
                "text": "\n".join(selected),
                "lines": [{"number": start + i, "text": text} for i, text in enumerate(selected)],
                "provenance": self._provenance(row),
                "message": "Evidence lines retrieved." if selected else "Requested range is beyond the document."}
