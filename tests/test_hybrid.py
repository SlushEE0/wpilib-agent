"""Behavioral structure, migration, scoping and optional local semantics tests."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wpilib_agent import embeddings, retrieval
from wpilib_agent.chunking import chunk_document
from wpilib_agent.knowledge import KnowledgeStore


class ConceptEncoder:
    """Test-only injected encoder with deliberately disjoint lexical concepts."""
    def encode(self, texts):
        return [[1.0, 0.0] if any(word in text.lower() for word in ("ownership", "interrupt", "cancel")) else [0.0, 1.0]
                for text in texts]


class StructureTests(unittest.TestCase):
    def test_interface_abstract_contract_is_not_a_call_or_field(self):
        text = 'public interface Trigger {\n/** Cancels ownership. */\nboolean cancel();\nint VALUE = factory();\n}'
        chunks = list(chunk_document(2, 'Trigger.java', text))
        method = next(item for item in chunks if item['context'] == 'Trigger.cancel')
        self.assertEqual((method['start_line'], method['end_line']), (2, 3))
        self.assertIn('Cancels ownership', method['text'])
        self.assertFalse(any(item['context'] == 'Trigger.factory' for item in chunks))

    def test_java_javadoc_nested_method_and_literal_braces(self):
        text = '\n'.join([
            'package example;', '/** Scheduler contract. */', 'public class Scheduler {',
            '  public static class Nested {', '    /** Interrupt releases ownership.',
            '     * @return whether cancellation succeeded', '     */',
            '    public boolean stop() {', '      String braces = "} {";',
            '      // } is not a closing brace', '      return true;', '    }', '  }', '}',
        ])
        chunks = list(chunk_document(17, 'Scheduler.java', text))
        method = next(item for item in chunks if item['context'] == 'Scheduler.Nested.stop')
        self.assertEqual(method['kind'], 'java-method')
        self.assertEqual((method['start_line'], method['end_line']), (5, 12))
        self.assertIn('@return', method['text'])
        self.assertIn('Scheduler.Nested.stop', method['indexed_text'])
        self.assertEqual(chunks, list(chunk_document(17, 'Scheduler.java', text)))
        covered = {line for item in chunks for line in range(item['start_line'], item['end_line'] + 1)}
        self.assertEqual(covered, set(range(1, 15)))

    def test_markdown_parent_context_long_section_and_fenced_heading(self):
        text = '# Commands\n## Cancellation\n.. warning:: lifecycle matters\n' + '\n'.join('detail {}'.format(i) for i in range(300)) + '\n```java\n# not a heading\n```'
        chunks = list(chunk_document(1, 'guide.md', text))
        sections = [item for item in chunks if item['context'] == 'Commands > Cancellation']
        self.assertGreater(len(sections), 1)
        self.assertTrue(all(item['end_line'] - item['start_line'] < 120 for item in sections))
        self.assertTrue(all('Commands > Cancellation' in item['indexed_text'] for item in sections))
        self.assertFalse(any(item['context'].endswith('not a heading') for item in chunks))
        self.assertIn('warning::', sections[0]['text'])

    def test_rst_ancestor_sections_preserve_directives(self):
        text = 'Commands\n========\nLifecycle\n---------\n.. warning:: interrupt releases requirements\n\n   Never reuse a running command.'
        chunks = list(chunk_document(1, 'guide.rst', text))
        item = next(item for item in chunks if item['context'] == 'Commands > Lifecycle')
        self.assertIn('.. warning::', item['text'])
        self.assertIn('Never reuse', item['text'])


class HybridTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = KnowledgeStore(Path(self.temp.name))

    def ingest(self, text, path='guide.md', library='wpilib', version='2026.2.1'):
        with patch('wpilib_agent.knowledge._download', return_value=text.encode()):
            return self.store.ingest_url('https://example.org/' + path, library, version)

    def require_numpy(self):
        try:
            import numpy
        except ImportError:
            self.skipTest('Optional NumPy is not installed')

    def build(self, encoder=None):
        self.require_numpy()
        return self.store.build_embeddings(model='test-only-injected', encoder=encoder or ConceptEncoder(), batch_size=1)

    def test_natural_language_or_terms_and_explicit_downgrade(self):
        self.ingest('# Lifecycle\nThe scheduler cancels an interrupted command.')
        result = self.store.search('How does scheduler cancellation ownership work?')
        self.assertEqual(len(result['results']), 1)
        self.assertEqual(result['retrieval']['effective_mode'], 'lexical')
        self.assertFalse(result['retrieval']['semantic']['available'])
        self.assertTrue(result['retrieval']['gaps'])
        with patch.object(embeddings, 'acquire_model', side_effect=AssertionError('search must never download')):
            self.store.search('scheduler')

    def test_semantic_discovery_without_shared_words(self):
        self.ingest('The interrupted command relinquishes subsystem requirements.', 'api.txt')
        self.ingest('Encoder samples wheel velocity.', 'sensor.txt')
        self.build()
        self.assertEqual(self.store.search('ownership', mode='lexical')['results'], [])
        found = self.store.search('ownership', mode='semantic', limit=1)
        self.assertEqual(found['results'][0]['provenance']['path'], 'api.txt')
        self.assertEqual(found['retrieval']['effective_mode'], 'semantic')
        hybrid = self.store.search('ownership')
        self.assertTrue(hybrid['retrieval']['semantic']['available'])
        self.assertEqual(hybrid['results'][0]['retrieval']['semantic']['rank'], 1)

    def test_filters_precede_semantic_rank_and_empty_scope_is_empty(self):
        self.ingest('interrupt old behavior', 'old.txt', version='2025.3.2')
        self.ingest('encoder current behavior', 'java/current.txt')
        self.ingest('interrupt vendor behavior', 'vendor.txt', library='vendor')
        self.build()
        result = self.store.search('ownership', mode='semantic', limit=1,
                                   scopes=[{'library': 'WPILIB', 'version': '2026.2.1'}], path='java/')
        self.assertEqual([item['provenance']['path'] for item in result['results']], ['java/current.txt'])
        self.assertEqual(self.store.search('ownership', mode='semantic', scopes=[])['results'], [])
        versions = self.store.search('ownership', mode='semantic', scopes=[{'library': 'wpilib', 'version': None}])
        self.assertEqual({item['provenance']['version'] for item in versions['results']}, {'2025.3.2', '2026.2.1'})
        intersect = self.store.search('ownership', mode='semantic', library='vendor', scopes=[{'library': 'wpilib'}])
        self.assertEqual(intersect['results'], [])

    def test_new_snapshot_and_rollback_expose_stale_state_without_using_old_vectors(self):
        first = self.ingest('interrupt behavior')
        self.build()
        old_id = self.store.search('ownership', mode='semantic')['results'][0]['document_id']
        self.ingest('new scheduler behavior')
        self.assertEqual(self.store.embedding_status()['state'], 'stale')
        found = self.store.search('scheduler')
        self.assertEqual(found['retrieval']['effective_mode'], 'lexical')
        self.assertIn('new scheduler', found['results'][0]['text'])
        self.assertIn('interrupt', self.store.read(old_id)['text'])
        self.ingest('interrupt behavior')
        self.assertEqual(self.store.embedding_status()['state'], 'ready')
        self.assertEqual(self.store.search('ownership', mode='semantic')['results'][0]['document_id'], old_id)

    def test_failed_embedding_replacement_preserves_previous_vectors(self):
        self.ingest('interrupt behavior')
        self.build()
        before = self.store.embedding_status()
        class Broken:
            def encode(self, texts):
                raise RuntimeError('encoder failed')
        with self.assertRaisesRegex(RuntimeError, 'encoder failed'):
            self.store.build_embeddings(model='replacement', encoder=Broken())
        self.assertEqual(self.store.embedding_status(), before)
        self.assertEqual(self.store.search('ownership', mode='semantic')['retrieval']['effective_mode'], 'semantic')

    def test_empty_model_vocabulary_is_explicitly_excluded_not_faked(self):
        self.ingest('interrupt behavior', 'api.txt')
        self.ingest('!!!', 'empty.txt')
        class SparseEncoder(ConceptEncoder):
            def encode(self, texts):
                return [[0.0, 0.0] if 'empty.txt' in text else [1.0, 0.0] for text in texts]
        result = self.build(SparseEncoder())
        self.assertEqual(result['chunk_count'], 1)
        self.assertEqual(result['excluded_chunks'], 1)
        self.assertEqual(result['exclusion_reasons'], {'no_model_vocabulary': 1})
        self.assertEqual(self.store.inventory()['document_count'], 2)

    def test_context_expansion_bounded_and_overlap_deduplicated(self):
        self.ingest('# Lifecycle\n' + '\n'.join('scheduler interruption {}'.format(i) for i in range(400)))
        found = self.store.search('scheduler', mode='lexical', limit=10)
        self.assertTrue(found['results'])
        for item in found['results']:
            self.assertLessEqual(len(item['lines']), 160)
            self.assertEqual(item['lines'][0]['number'], item['start_line'])
        ordered = sorted((item['start_line'], item['end_line']) for item in found['results'])
        self.assertTrue(all(left[1] < right[0] for left, right in zip(ordered, ordered[1:])))

    def test_automatic_migration_preserves_history_ids_and_is_atomic_on_failure(self):
        first = self.ingest('old scheduler behavior')
        old_id = self.store.search('scheduler')['results'][0]['document_id']
        self.ingest('new scheduler behavior')
        with sqlite3.connect(str(self.store.database)) as db:
            db.execute('DROP TABLE evidence_fts')
            db.execute('DROP TABLE evidence_chunks')
            db.execute('DROP TABLE index_state')
            db.execute('CREATE VIRTUAL TABLE chunks USING fts5(text,document_id UNINDEXED,start_line UNINDEXED,end_line UNINDEXED)')
            db.execute("INSERT INTO chunks VALUES ('legacy evidence',?,1,1)", (old_id,))
        original = retrieval.insert_document
        def broken(db, document_id, path, content):
            original(db, document_id, path, content)
            raise RuntimeError('migration failed')
        with patch.object(retrieval, 'insert_document', side_effect=broken):
            with self.assertRaisesRegex(RuntimeError, 'migration failed'):
                KnowledgeStore(Path(self.temp.name))
        with sqlite3.connect(str(self.store.database)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM chunks').fetchone()[0], 1)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='evidence_chunks'").fetchone())
        migrated = KnowledgeStore(Path(self.temp.name))
        self.assertIn('old scheduler', migrated.read(old_id)['text'])
        self.ingest('old scheduler behavior')
        self.assertEqual(migrated.search('scheduler')['results'][0]['document_id'], old_id)
        with sqlite3.connect(str(migrated.database)) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='chunks'").fetchone())


if __name__ == '__main__':
    unittest.main()
