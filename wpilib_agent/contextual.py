"""Sentence-transformer adapter with explicit local-only inference."""
class Encoder:
    def __init__(self, path):
        from sentence_transformers import SentenceTransformer
        import torch
        torch.set_num_threads(4)
        self.model = SentenceTransformer(str(path), device="cpu", local_files_only=True, trust_remote_code=False)

    def encode(self, texts):
        return self.model.encode(texts, batch_size=64, normalize_embeddings=True, show_progress_bar=False,
                                 convert_to_numpy=True)
