import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wpilib_agent.knowledge import KnowledgeStore


class RerankingBoundaries(unittest.TestCase):
    def test_reranking_never_receives_other_versions_and_failure_is_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            store = KnowledgeStore(Path(directory))
            for version in ("2026.2.1", "2027.1.1"):
                with patch("wpilib_agent.knowledge._download", return_value=("# contract\ntrajectory events " + version).encode()):
                    store.ingest_url("https://official.example/" + version + "/contract.md", "wpilib", version)
            state = {"available": True, "backend": "injected", "reranker": {"model": "test-only"}}
            observed = []
            def rank(query, candidates, metadata):
                observed.extend(text for _, text in candidates)
                return [(identity, 1.0) for identity, _ in candidates]
            with patch("wpilib_agent.embeddings.rank", return_value=([], state)), patch("wpilib_agent.reranking.rank", side_effect=rank):
                result = store.search("trajectory events", "wpilib", "2026.2.1")
            self.assertTrue(result["retrieval"]["reranker"]["available"])
            self.assertTrue(observed)
            self.assertTrue(all("2027.1.1" not in text for text in observed))
            with patch("wpilib_agent.embeddings.rank", return_value=([], state)), patch("wpilib_agent.reranking.rank", side_effect=ValueError("model changed")):
                result = store.search("trajectory events", "wpilib", "2026.2.1")
            self.assertFalse(result["retrieval"]["reranker"]["available"])
            self.assertIn("model changed", result["retrieval"]["reranker"]["message"])
            self.assertTrue(result["results"])


if __name__ == "__main__":
    unittest.main()
