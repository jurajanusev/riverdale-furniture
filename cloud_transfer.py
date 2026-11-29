"""Temporary, explicitly enabled import that preserves existing cloud records."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
from threading import Lock

from flask import jsonify, request

LOCK = Lock()


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def merge_database(data, target, apply=False):
    digest = hashlib.sha256(data).hexdigest()
    folder = target.parent / 'migration-backups'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    receipt = folder / (digest + '.json')
    if receipt.exists():
        return dict(json.loads(receipt.read_text()), replay=True)
    if not data.startswith(b'SQLite format 3\0'):
        raise ValueError('Expected a SQLite backup')
    with tempfile.TemporaryDirectory(dir=folder) as temporary:
        source_path = Path(temporary) / 'source.sqlite3'
        source_path.write_bytes(data)
        source = sqlite3.connect(source_path.as_uri() + '?mode=ro', uri=True)
        source.row_factory = sqlite3.Row
        source.execute('PRAGMA trusted_schema=OFF')
        if source.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            source.close()
            raise ValueError('Source integrity check failed')
        for table in ('share_links', 'architect_choices'):
            if source.execute('SELECT count(*) FROM ' + table).fetchone()[0]:
                source.close()
                raise ValueError('Source contains relationship data requiring a separate migration')
        rows = source.execute('SELECT * FROM products ORDER BY id').fetchall()
        source.close()
        if len(rows) > 50000:
            raise ValueError('Source exceeds migration limit')
        cloud = sqlite3.connect(target, timeout=30)
        cloud.row_factory = sqlite3.Row
        try:
            if apply:
                cloud.execute('BEGIN IMMEDIATE')
            existing = cloud.execute('SELECT * FROM products').fetchall()
            def identity(row):
                return tuple(row[k] if k in row.keys() else ''
                             for k in ('product_url', 'space_id', 'room', 'item_type'))
            ids = {r['internal_id']: identity(r) for r in existing}
            identities = {identity(r) for r in existing}
            candidates, conflicts, matched, duplicates = [], 0, 0, 0
            original_identities = set(identities)
            renumbered = 0
            next_number = cloud.execute('SELECT COALESCE(MAX(id),0)+1 FROM products').fetchone()[0]
            for row in rows:
                product_identity = identity(row)
                if product_identity in original_identities:
                    matched += 1
                elif product_identity in identities:
                    duplicates += 1
                else:
                    row = dict(row)
                    while 'RIV-ITEM-%04d' % next_number in ids:
                        next_number += 1
                    allocated = 'RIV-ITEM-%04d' % next_number
                    if row['internal_id'] != allocated:
                        renumbered += 1
                    row['id'] = next_number
                    row['internal_id'] = allocated
                    next_number += 1
                    candidates.append(row)
                    ids[row['internal_id']] = product_identity
                    identities.add(product_identity)
            result = {'source_sha256': digest, 'source_products': len(rows),
                      'cloud_products_before': len(existing), 'to_add': len(candidates),
                      'preserved_cloud_matches': matched, 'source_duplicates': duplicates,
                      'identity_conflicts': conflicts, 'renumbered': renumbered, 'applied': False}
            if not apply or conflicts:
                return result
            backup_path = folder / (digest + '-cloud-before.sqlite3')
            if not backup_path.exists():
                snapshot = sqlite3.connect(target)
                backup = sqlite3.connect(backup_path)
                snapshot.backup(backup)
                backup.close()
                snapshot.close()
            (folder / (digest + '-source.sqlite3')).write_bytes(data)
            columns = [r[1] for r in cloud.execute('PRAGMA table_info(products)')
                       if r[1] in rows[0].keys()] if rows else []
            statement = ('INSERT INTO products (' + ','.join(map(quoted, columns)) + ') '
                         'VALUES (' + ','.join('?' for _ in columns) + ')')
            preserved = {t: cloud.execute('SELECT count(*) FROM ' + t).fetchone()[0]
                         for t in ('share_links', 'architect_choices')}
            for row in candidates:
                cloud.execute(statement, tuple(row[c] for c in columns))
            for table, count in preserved.items():
                assert cloud.execute('SELECT count(*) FROM ' + table).fetchone()[0] == count
            cloud.commit()
            result.update(applied=True, added=len(candidates), preserved_relationships=preserved,
                          cloud_products_after=cloud.execute('SELECT count(*) FROM products').fetchone()[0])
            receipt.write_text(json.dumps(result, indent=2))
            return result
        finally:
            cloud.close()


def register_transfer(app):
    @app.post('/api/runtime-migration', endpoint='runtime_migration')
    def transfer():
        expected = os.environ.get('RIVERDALE_MIGRATION_KEY', '')
        supplied = request.headers.get('X-Migration-Key', '')
        if not expected or not supplied or not secrets.compare_digest(expected, supplied):
            return '', 404
        data = request.get_data()
        if not data or len(data) > 2 * 1024 * 1024:
            return jsonify(error='Invalid backup size'), 400
        if not secrets.compare_digest(hashlib.sha256(data).hexdigest(), request.headers.get('X-Content-SHA256', '')):
            return jsonify(error='Checksum mismatch'), 400
        import database
        try:
            with LOCK:
                result = merge_database(data, database.DB_PATH, request.args.get('apply') == '1')
            return jsonify(result), 409 if result['identity_conflicts'] else 200
        except (ValueError, sqlite3.Error):
            return jsonify(error='Backup validation failed; existing data preserved'), 400
