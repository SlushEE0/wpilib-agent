"""Optional real local model2vec embeddings; never downloaded during retrieval."""

import hashlib
import json
import sys
from pathlib import Path

DEFAULT_MODEL = "sentence-transformers/all-MiniLM-L6-v2"

_MODEL_CACHE = {}


def _model_signature(path):
    return tuple((str(file.relative_to(path)), file.stat().st_size, file.stat().st_mtime_ns)
                 for file in sorted(Path(path).rglob("*")) if file.is_file())


class SemanticUnavailable(ValueError):
    pass


def dependencies():
    if sys.version_info < (3, 10):
        raise SemanticUnavailable("Local semantics requires Python >=3.10 and the semantic extra; lexical retrieval remains available")
    try:
        import numpy as np
        from model2vec import StaticModel
    except ImportError as exc:
        raise SemanticUnavailable("Install wpilib-agent[semantic] for local model2vec retrieval: " + str(exc)) from exc
    return np, StaticModel


def model_manifest(path):
    entries = []
    for file in sorted(Path(path).rglob("*")):
        if file.is_file():
            digest = hashlib.sha256()
            with file.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            entries.append((file.relative_to(path).as_posix(), digest.hexdigest()))
    if not entries:
        raise SemanticUnavailable("Local embedding model has no files: " + str(path))
    return hashlib.sha256(json.dumps(entries).encode()).hexdigest()


def acquire_model(cache, model, revision=None):
    np, StaticModel = dependencies()
    backend = "sentence-transformers" if model.startswith("sentence-transformers/") else "model2vec"
    local = Path(model).expanduser()
    if local.is_dir():
        location = local.resolve()
        resolved_revision = None
    else:
        try:
            from huggingface_hub import snapshot_download
            location = Path(snapshot_download(repo_id=model, revision=revision,
                                              allow_patterns=["config.json", "config_sentence_transformers.json", "sentence_bert_config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json", "vocab.txt", "modules.json", "1_Pooling/config.json", "0_StaticEmbedding/model.safetensors", "0_StaticEmbedding/tokenizer.json"],
                                              cache_dir=str(Path(cache) / "models")))
        except Exception as exc:
            raise SemanticUnavailable("Cannot acquire local embedding model: " + str(exc)) from exc
        resolved_revision = location.name
    manifest = model_manifest(location)
    try:
        if backend == "sentence-transformers":
            from .contextual import Encoder
            encoder = Encoder(location)
        else:
            encoder = StaticModel.from_pretrained(str(location))
    except Exception as exc:
        raise SemanticUnavailable("Cannot load local model2vec model: " + str(exc)) from exc
    _MODEL_CACHE.clear()
    _MODEL_CACHE[(str(location), manifest, _model_signature(location))] = encoder
    return encoder, {"model": model, "revision": resolved_revision,
                     "requested_revision": revision, "model_path": str(location),
                     "model_sha256": manifest, "model_signature": _model_signature(location), "backend": backend}


def load_model(metadata):
    np, StaticModel = dependencies()
    path = Path(metadata["model_path"])
    if not path.is_dir():
        raise SemanticUnavailable("Local model files are missing; rebuild embeddings")
    key = (str(path), metadata["model_sha256"], _model_signature(path))
    cached = _MODEL_CACHE.get(key)
    if cached is not None:
        return cached
    if model_manifest(path) != metadata["model_sha256"]:
        raise SemanticUnavailable("Local model files changed; rebuild embeddings")
    try:
        if metadata.get("backend") == "sentence-transformers":
            from .contextual import Encoder
            encoder = Encoder(path)
        else:
            encoder = StaticModel.from_pretrained(str(path))
    except Exception as exc:
        raise SemanticUnavailable("Cannot load indexed local embedding model: " + str(exc)) from exc
    _MODEL_CACHE.clear()
    _MODEL_CACHE[key] = encoder
    return encoder


def vectors(encoder, texts, allow_empty=False):
    try:
        import numpy as np
    except ImportError as exc:
        raise SemanticUnavailable("NumPy is required for semantic retrieval") from exc
    matrix = np.asarray(encoder.encode(texts), dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[0] != len(texts) or matrix.shape[1] == 0 or not np.isfinite(matrix).all():
        raise SemanticUnavailable("Encoder returned invalid embedding vectors")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    nonempty = norms[:, 0] > 0
    if not nonempty.all() and not allow_empty:
        raise SemanticUnavailable("Encoder returned zero-length embedding vectors; query has no model vocabulary")
    if allow_empty:
        return matrix[nonempty] / norms[nonempty], nonempty
    return matrix / norms


def corpus_fingerprint(db):
    digest = hashlib.sha256()
    for row in db.execute("SELECT c.id FROM evidence_chunks c JOIN documents d ON d.id=c.document_id "
                          "JOIN sources s ON s.active_snapshot=d.snapshot_id ORDER BY c.id"):
        digest.update(row[0].encode("ascii"))
    return digest.hexdigest()


def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS embedding_state (id INTEGER PRIMARY KEY CHECK(id=1), metadata TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS embedding_vectors (chunk_id TEXT PRIMARY KEY, vector BLOB NOT NULL)")


def status(db):
    row = db.execute("SELECT metadata FROM embedding_state WHERE id=1").fetchone()
    if row is None:
        return {"available": False, "state": "missing", "message": "No semantic index; build embeddings for conceptual retrieval"}
    metadata = json.loads(row[0])
    stale = metadata["corpus_fingerprint"] != corpus_fingerprint(db)
    if stale:
        return dict(metadata, available=False, state="stale", message="Active source/chunk index changed; rebuild embeddings")
    if metadata["backend"] in {"model2vec", "sentence-transformers"}:
        import importlib.util
        package = "sentence_transformers" if metadata["backend"] == "sentence-transformers" else "model2vec"
        if sys.version_info < (3, 10) or importlib.util.find_spec(package) is None or importlib.util.find_spec("numpy") is None:
            return dict(metadata, available=False, state="unavailable", message="Local semantics requires Python >=3.10 and wpilib-agent[semantic]; lexical retrieval remains available")
        path = Path(metadata["model_path"])
        try:
            signature = json.loads(json.dumps(_model_signature(path)))
            if not path.is_dir() or signature != metadata.get("model_signature"):
                return dict(metadata, available=False, state="stale", message="Local embedding model files changed or are missing; rebuild embeddings")
        except OSError as exc:
            return dict(metadata, available=False, state="unavailable", message="Cannot read local model files: " + str(exc))
    return dict(metadata, available=True, state="ready", message="Local semantic index ready")


def build(store, model=DEFAULT_MODEL, revision=None, encoder=None, batch_size=128, reranker_model=None):
    from contextlib import closing
    if batch_size < 1:
        raise SemanticUnavailable("Embedding batch size must be positive")
    if encoder is None:
        encoder, metadata = acquire_model(store.cache, model, revision)
    else:
        metadata = {"model": model, "revision": revision, "backend": "injected", "model_path": None,
                    "model_sha256": None}
    if reranker_model is not None:
        from .reranking import acquire
        metadata["reranker"] = acquire(store.cache, reranker_model)
    # A read transaction pins the corpus while encoding. Replacement is staged
    # in a connection-local table; failures cannot alter the previous index.
    with closing(store._connect()) as db:
        db.execute("BEGIN")
        fingerprint = corpus_fingerprint(db)
        cursor = db.execute("SELECT c.id,c.indexed_text FROM evidence_chunks c JOIN documents d ON d.id=c.document_id "
                            "JOIN sources s ON s.active_snapshot=d.snapshot_id ORDER BY c.id")
        db.execute("CREATE TEMP TABLE staged_vectors(chunk_id TEXT PRIMARY KEY, vector BLOB NOT NULL)")
        count, dimension, excluded = 0, None, 0
        while True:
            rows = cursor.fetchmany(batch_size)
            if not rows:
                break
            matrix, nonempty = vectors(encoder, [row["indexed_text"] for row in rows], allow_empty=True)
            excluded += len(rows) - int(nonempty.sum())
            rows = [row for row, keep in zip(rows, nonempty) if keep]
            if dimension is not None and dimension != matrix.shape[1]:
                raise SemanticUnavailable("Encoder dimension changed between batches")
            dimension = matrix.shape[1]
            db.executemany("INSERT INTO staged_vectors VALUES (?,?)",
                           [(row["id"], vector.astype("<f4", copy=False).tobytes()) for row, vector in zip(rows, matrix)])
            count += len(rows)
        if count == 0:
            raise SemanticUnavailable("No active chunks to embed; ingest official sources first")
        # Commit only temp staging, then acquire a write reservation and verify
        # no ingestion/rollback changed the snapshot before atomic replacement.
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        if corpus_fingerprint(db) != fingerprint:
            raise SemanticUnavailable("Sources changed while building; previous embeddings retained; retry build")
        db.execute("DELETE FROM embedding_vectors")
        metadata.update(corpus_fingerprint=fingerprint, chunk_count=count, dimension=dimension,
                        excluded_chunks=excluded, exclusion_reasons={"no_model_vocabulary": excluded} if excluded else {})
        db.execute("INSERT INTO embedding_vectors SELECT * FROM staged_vectors")
        db.execute("INSERT OR REPLACE INTO embedding_state VALUES (1,?)", (json.dumps(metadata, sort_keys=True),))
        db.commit()
    store._semantic_encoder = encoder
    store._semantic_identity = metadata
    return dict(metadata, available=True, state="ready")


def rank(store, db, query, eligible, limit):
    info = status(db)
    if not info["available"] or not eligible:
        return [], info
    try:
        import numpy as np
        identity = {key: value for key, value in info.items() if key not in {"available", "state", "message"}}
        if info["backend"] != "injected":
            store._semantic_encoder = load_model(info)
            store._semantic_identity = identity
        elif store._semantic_encoder is None or store._semantic_identity != identity:
            raise SemanticUnavailable("Injected encoder is not available in this process")
        query_vector = vectors(store._semantic_encoder, [query])[0]
        if len(query_vector) != info["dimension"]:
            raise SemanticUnavailable("Query encoder dimension differs from the semantic index")
        best = []
        # Read bounded batches, filtering before cosine/topK, never after.
        cursor = db.execute("SELECT chunk_id,vector FROM embedding_vectors ORDER BY chunk_id")
        while True:
            rows = cursor.fetchmany(512)
            if not rows:
                break
            rows = [row for row in rows if row["chunk_id"] in eligible]
            if not rows:
                continue
            matrix = np.vstack([np.frombuffer(row["vector"], dtype="<f4") for row in rows])
            scores = matrix @ query_vector
            best.extend((row["chunk_id"], float(score)) for row, score in zip(rows, scores))
            best = sorted(best, key=lambda pair: (-pair[1], pair[0]))[:limit]
        return best, info
    except (ImportError, SemanticUnavailable, ValueError, OSError) as exc:
        return [], dict(info, available=False, state="unavailable", message=str(exc))
