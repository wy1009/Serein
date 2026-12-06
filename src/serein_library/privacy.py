"""Visibility of canonical Serein IDs and their bound originals, in one SQLite snapshot."""
import hashlib
import json
from pathlib import Path

from . import store


def exists(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def flag(path, identifier, value=None):
    with store.connect(path, write=value is not None) as db:
        db.execute('BEGIN' if value is None else 'BEGIN IMMEDIATE')
        if identifier.startswith('event:'):
            if not exists(db, 'documents'):
                raise store.SourceUnavailable('记忆不存在')
            row = db.execute("SELECT 1 FROM documents WHERE kind='event' AND id=?", (identifier[6:],)).fetchone()
        else:
            row = db.execute("SELECT 1 FROM companion_material WHERE id=?", (identifier,)).fetchone()
        if not row:
            raise store.SourceUnavailable('记忆不存在')
        if value is True:
            db.execute('INSERT OR IGNORE INTO companion_private(id) VALUES (?)', (identifier,))
        elif value is False:
            db.execute('DELETE FROM companion_private WHERE id=?', (identifier,))
        marked = bool(db.execute('SELECT 1 FROM companion_private WHERE id=?', (identifier,)).fetchone())
        result = {'private': marked}
        if not marked and identifier.startswith('event:') and identifier in hidden_ids(db):
            result['related_private'] = True
        return result


def hidden_ids(db):
    hidden = {row[0] for row in db.execute('SELECT id FROM companion_private')}
    if not hidden:
        return hidden
    has_events = any(i.startswith('event:') for i in hidden)
    imported = db.execute('SELECT 1 FROM companion_material_source WHERE id IN (SELECT id FROM companion_private) LIMIT 1').fetchone()
    if not has_events and not imported:
        return hidden
    # Event bodies can be revised under a successor ID. Also protect documents
    # that share the exact bound source with a private event or imported material.
    if has_events and exists(db, 'fact_event_replacement_edges'):
        hidden.update(r[0] for r in db.execute("""WITH RECURSIVE successors(id) AS (
            SELECT substr(id,7) FROM companion_private WHERE id LIKE 'event:%'
            UNION SELECT e.successor_id FROM fact_event_replacement_edges e JOIN successors s ON s.id=e.predecessor_id
        ) SELECT 'event:'||id FROM successors"""))
    if exists(db, 'raw_events'):
        hidden.update(r[0] for r in db.execute("""SELECT 'raw:'||r.id FROM companion_material_source m
            JOIN raw_events r ON r.id=m.raw_id AND r.event_hash=m.event_hash
            WHERE m.id IN (SELECT id FROM companion_private)"""))
    if exists(db, 'raw_events') and exists(db, 'evidence_bindings'):
        # Filter each table against the same set of source coordinates. Joining
        # on json_extract on both sides makes SQLite rescan every binding per key.
        protected_events = [i[6:] for i in hidden if i.startswith('event:')]
        hidden.update(r[0] for r in db.execute("""WITH private_keys AS (
            SELECT s.source_key FROM evidence_bindings b JOIN sources s ON s.id=b.source_id
            WHERE b.document_id IN (SELECT value FROM json_each(?))
            UNION SELECT json_array(r.source,r.session_id,r.source_event_id) FROM companion_material_source m
            JOIN raw_events r ON r.id=m.raw_id AND r.event_hash=m.event_hash WHERE m.id IN (SELECT id FROM companion_private)
        ), coords AS (SELECT json_extract(source_key,'$[0]') src,json_extract(source_key,'$[1]') session,
            json_extract(source_key,'$[2]') mid FROM private_keys WHERE json_valid(source_key))
        SELECT 'raw:'||r.id FROM raw_events r WHERE (r.source,r.session_id,r.source_event_id) IN (SELECT * FROM coords)
        UNION SELECT d.kind||':'||d.id FROM documents d JOIN evidence_bindings b ON b.document_id=d.id AND b.active=1
            JOIN sources s ON b.source_id=s.id WHERE json_valid(s.source_key) AND
            (json_extract(s.source_key,'$[0]'),json_extract(s.source_key,'$[1]'),json_extract(s.source_key,'$[2]'))
            IN (SELECT * FROM coords)
        """, (json.dumps(protected_events),)))
    return hidden


def current_hidden_ids(path):
    with store.connect(path) as db:
        db.execute('BEGIN')
        return hidden_ids(db)


def shared_document(doc, hidden):
    if doc['id'] in hidden or any(r['id'] in hidden for r in doc.get('evidence', [])):
        return None
    if 'imported_source_ids' in doc:
        return {**doc, 'imported_source_ids': [i for i in doc['imported_source_ids'] if i not in hidden]}
    return doc


def excluded_events(path):
    with store.connect(path) as db:
        db.execute('BEGIN')
        if not exists(db, 'companion_private'):
            return set()
        return {i for i in hidden_ids(db) if i.startswith(('event:', 'scene:'))}


def has_private(path):
    # Listing tools is supported before an empty deployment creates its DB.
    if not Path(path).exists():
        return False
    with store.connect(path) as db:
        return exists(db, 'companion_private') and bool(db.execute('SELECT 1 FROM companion_private LIMIT 1').fetchone())


def privacy_version(path):
    """Salt legacy chat's frozen recall cache when the owner's selection changes."""
    with store.connect(path) as db:
        if not exists(db, 'companion_private'):
            return ''
        ids = [r[0] for r in db.execute('SELECT id FROM companion_private ORDER BY id')]
        return hashlib.sha256(json.dumps(ids).encode()).hexdigest() if ids else ''
