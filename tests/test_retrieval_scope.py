import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wpilib_agent.knowledge import KnowledgeStore


class RetrievalScopeTests(unittest.TestCase):
    def test_java_contract_lookup_can_exclude_cpp_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            store = KnowledgeStore(Path(temp))
            with patch("wpilib_agent.knowledge._download", return_value=b"angleModulus Java contract"):
                store.ingest_url("https://example.org/src/main/java/MathUtil.java", "wpilib", "2026.2.1")
            with patch("wpilib_agent.knowledge._download", return_value=b"angleModulus native contract"):
                store.ingest_url("https://example.org/src/main/native/MathUtil.h", "wpilib", "2026.2.1")
            result = store.search("angleModulus", "wpilib", "2026.2.1", path="src/main/java")
            self.assertEqual([item["text"] for item in result["results"]], ["angleModulus Java contract"])
            result = store.search("angleModulus", "wpilib", "2026.2.1", path="not-present")
            self.assertEqual(result["results"], [])
            self.assertIn("retrieval gap", result["message"])


if __name__ == "__main__":
    unittest.main()
