import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from flask import Flask
from cloud_transfer import merge_database, register_transfer


class TransferTests(unittest.TestCase):
    def test_route_is_disabled_and_rejects_wrong_key_and_checksum(self):
        app = Flask(__name__)
        register_transfer(app)
        client = app.test_client()
        with patch.dict(os.environ, {'RIVERDALE_MIGRATION_KEY': ''}):
            self.assertEqual(client.post('/api/runtime-migration').status_code, 404)
        with patch.dict(os.environ, {'RIVERDALE_MIGRATION_KEY': 'test-only'}):
            self.assertEqual(client.post('/api/runtime-migration', headers={'X-Migration-Key': 'wrong'}).status_code, 404)
            self.assertEqual(client.post('/api/runtime-migration', data=b'data', headers={'X-Migration-Key': 'test-only'}).status_code, 400)

    def test_merge_preserves_cloud_choices_and_supports_safe_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, rows in [('cloud', [('same', 'url1', 'cloud edit')]),
                               ('source', [('same', 'url1', 'old local edit'), ('new', 'url2', 'local new')])]:
                c = sqlite3.connect(root / (name + '.db'))
                c.executescript('CREATE TABLE products(id INTEGER PRIMARY KEY, internal_id TEXT UNIQUE, product_url TEXT, notes TEXT); CREATE TABLE share_links(id INTEGER); CREATE TABLE architect_choices(id INTEGER, product_id INTEGER);')
                c.executemany('INSERT INTO products(internal_id,product_url,notes) VALUES (?,?,?)', rows)
                if name == 'cloud':
                    c.execute('INSERT INTO share_links VALUES (8)')
                    c.execute('INSERT INTO architect_choices VALUES (18,1)')
                c.commit(); c.close()
            blob = (root / 'source.db').read_bytes()
            dry = merge_database(blob, root / 'cloud.db')
            self.assertEqual((dry['to_add'], dry['preserved_cloud_matches']), (1, 1))
            applied = merge_database(blob, root / 'cloud.db', True)
            self.assertTrue(applied['applied'])
            self.assertEqual(applied['cloud_products_after'], 2)
            self.assertTrue(merge_database(blob, root / 'cloud.db', True)['replay'])
            c = sqlite3.connect(root / 'cloud.db')
            self.assertEqual(c.execute('SELECT notes FROM products WHERE id=1').fetchone()[0], 'cloud edit')
            self.assertEqual(c.execute('SELECT product_id FROM architect_choices').fetchone()[0], 1)
            c.close()
            self.assertTrue(list((root / 'migration-backups').glob('*-cloud-before.sqlite3')))

    def test_independent_local_numbers_are_reassigned_without_cloud_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, url in [('cloud', 'one'), ('source', 'different')]:
                c = sqlite3.connect(root / (name + '.db'))
                c.executescript('CREATE TABLE products(id INTEGER PRIMARY KEY, internal_id TEXT, product_url TEXT); CREATE TABLE share_links(id INTEGER); CREATE TABLE architect_choices(id INTEGER);')
                c.execute('INSERT INTO products VALUES (1,?,?)', ('same', url))
                c.commit(); c.close()
            result = merge_database((root / 'source.db').read_bytes(), root / 'cloud.db', True)
            self.assertEqual(result['identity_conflicts'], 0)
            self.assertEqual(result['renumbered'], 1)
            self.assertTrue(result['applied'])
            c = sqlite3.connect(root / 'cloud.db')
            self.assertEqual(c.execute('SELECT product_url FROM products WHERE internal_id=?', ('same',)).fetchone()[0], 'one')
            self.assertEqual(c.execute('SELECT count(DISTINCT internal_id) FROM products').fetchone()[0], 2)
            c.close()


if __name__ == '__main__':
    unittest.main()
