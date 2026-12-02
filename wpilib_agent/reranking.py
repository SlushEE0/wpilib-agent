"""Local cross-encoder relevance ranking; explicit acquisition, no search downloads."""
from pathlib import Path

from .embeddings import SemanticUnavailable, model_manifest, _model_signature

DEFAULT_RERANKER = "cross-encoder/ms-marco-MiniLM-L6-v2"
_CACHE = {}


def acquire(cache, model=DEFAULT_RERANKER, revision=None):
    try:
        from huggingface_hub import snapshot_download
        from sentence_transformers import CrossEncoder
    except ImportError as exc:
        raise SemanticUnavailable("Install the semantic extra for local reranking: " + str(exc)) from exc
    location = Path(snapshot_download(model, revision=revision, cache_dir=str(Path(cache) / "models"),
                                     allow_patterns=["config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json", "vocab.txt", "sentence_bert_config.json"]))
    identity = {"model": model, "revision": location.name, "model_path": str(location),
                "model_sha256": model_manifest(location), "model_signature": _model_signature(location)}
    encoder = CrossEncoder(str(location), device="cpu", local_files_only=True, trust_remote_code=False)
    _CACHE[(str(location), identity["model_sha256"])] = encoder
    return identity


def rank(query, candidates, metadata):
    """Candidates are already version scoped; scores are relevance, not truth."""
    from sentence_transformers import CrossEncoder
    path = Path(metadata["model_path"])
    if not path.is_dir() or _model_signature(path) != tuple(tuple(x) for x in metadata["model_signature"]):
        raise SemanticUnavailable("Local reranker files changed or missing; explicitly rebuild embeddings")
    key = (str(path), metadata["model_sha256"])
    if key not in _CACHE:
        if model_manifest(path) != metadata["model_sha256"]:
            raise SemanticUnavailable("Local reranker checksum changed")
        _CACHE[key] = CrossEncoder(str(path), device="cpu", local_files_only=True, trust_remote_code=False)
    scores = _CACHE[key].predict([(query, text) for _, text in candidates], batch_size=32, show_progress_bar=False)
    return sorted(((identity, float(score)) for (identity, _), score in zip(candidates, scores)), key=lambda x: -x[1])
