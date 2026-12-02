import sqlite3
import tempfile
from pathlib import Path
import unittest

from wpilib_agent.knowledge import KnowledgeStore


class ConcurrentIndexTests(unittest.TestCase):
    def test_existing_store_read_does_not_wait_for_embedding_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            store = KnowledgeStore(Path(directory))
            with sqlite3.connect(store.database) as writer:
                writer.execute("BEGIN IMMEDIATE")
                reopened = KnowledgeStore(Path(directory))
                self.assertEqual(reopened.inventory()["source_count"], 0)
                self.assertEqual(reopened.embedding_status()["state"], "missing")


if __name__ == "__main__":
    unittest.main()
