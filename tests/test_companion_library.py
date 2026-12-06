import asyncio
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from serein_library import store, search


@unittest.skipUnless(importlib.util.find_spec("serein") and importlib.util.find_spec("mcp"), "requires the Serein runtime")
class Materials(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / 'serein.db'
        self.db.touch()
        store.setup(self.db)
        self.settings = SimpleNamespace(database=self.db)

    def test_polaris_original_requires_active_binding_and_scope(self):
        with store.connect(self.db, write=True) as db, db:
            db.executescript("""
                CREATE TABLE raw_events(id INTEGER PRIMARY KEY,source,session_id,source_event_id,role,
                    text,event_hash,created_at,metadata_json);
                CREATE TABLE aru_scope(session PRIMARY KEY, allowed);
                CREATE TABLE aru_original(source,session,mid,role,text,stamp,seq);
                INSERT INTO aru_scope VALUES('room',1);
                INSERT INTO raw_events VALUES(1,'polaris','room','message','user','test','h','2025-01-01','{}');
                INSERT INTO aru_original VALUES('polaris','room','message','user','test',1,1);
            """)
            self.assertEqual(list(store.original_rows(db)), [])
            db.execute('CREATE TABLE polaris_bindings(room,source,session,mid,version)')
            self.assertEqual(list(store.original_rows(db)), [])
            db.execute("INSERT INTO polaris_bindings VALUES('room','polaris','room','message','v1')")
            self.assertEqual([r['id'] for r in store.original_rows(db, message=('room','message'))], [1])
            db.execute("UPDATE aru_scope SET allowed=0")
            self.assertEqual(list(store.original_rows(db, number=1)), [])

    def test_shared_search_checks_all_hits_after_opening_the_last(self):
        from serein_library import api, privacy

        ids = [store.create(self.db, '信息卡', name, name) for name in ('花园', '海边')]
        hits = [{'id': ident, 'revision': 1, 'title': name, 'passage': name, 'relevance': .99}
                for ident, name in zip(ids, ('花园', '海边'))]
        open_source = api.open_source

        def open_while_editing(path, ident, **kwargs):
            doc = open_source(path, ident, **kwargs)
            if ident == ids[-1]:
                privacy.flag(path, ids[0], True)
            return doc

        with patch.object(api, 'search', return_value={'items': hits, 'warnings': []}), \
             patch.object(api, 'open_source', side_effect=open_while_editing), \
             patch.object(privacy, 'hidden_ids', wraps=privacy.hidden_ids) as exclusions:
            result = api.search_with_open_actions(self.settings, '花园和海边', '信息卡', 10, shared=True)
        self.assertEqual(exclusions.call_count, 1)
        self.assertEqual([item['id'] for item in result['items']], [ids[1]])
        self.assertEqual(result['items'][0]['opened']['content'], '海边')
        self.assertNotIn('花园', str(result))

    def test_entry_memories_use_live_bodies_and_legacy_import_does_not_undo_edits(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from serein_library.api import routes
        app = FastAPI()
        app.include_router(routes(self.settings, []))
        client = TestClient(app, base_url='http://testserver/v1/library/')
        legacy = {'entries': ['喜欢茶', '  ', '周五有课']}
        self.assertTrue(client.post('entry-memories/import', json=legacy).json()['imported'])
        rows = client.get('materials').json()['items']
        old = next(r for r in rows if r['preview'] == '喜欢茶')
        normal = store.create(self.db, '信息卡', '可检索资料', '普通正文')
        saved = client.post('materials', json={'kind':'条目记忆',
                            'content':'喜欢的颜色是蓝色', 'request_id':'new-entry'}).json()
        url = 'materials/' + saved['id']
        self.assertEqual(client.get('entry-memories').json()['items'], ['喜欢茶', '周五有课', '喜欢的颜色是蓝色'])
        self.assertEqual(client.patch('materials/' + old['id'], json={'expected_revision':1, 'content':'喜欢水'}).status_code, 200)
        self.assertEqual(client.request('DELETE', url, json={'expected_revision':1}).status_code, 200)
        removed = next(r for r in rows if r['preview'] == '周五有课')
        client.request('DELETE', 'materials/' + removed['id'], json={'expected_revision':1}).raise_for_status()
        client.post('entry-memories/import', json=legacy).raise_for_status()
        self.assertEqual(client.get('entry-memories').json(), {'items':['喜欢水']})
        self.assertEqual([r['id'] for r in store.catalog(self.db)], [normal])
        self.assertEqual(client.get('materials/' + old['id'] + '/history').json()['current_revision'], 2)
        self.assertEqual(saved['title'], '')
        for kind in store.CATEGORIES:
            self.assertEqual(client.post('materials', json={'kind': kind, 'content': '资料', 'request_id': kind}).status_code, 422)
        with patch.object(search, 'models') as models:
            found = client.post('search', json={'query': '喜欢水', 'kind': store.ENTRY}).json()
            self.assertEqual(found['warnings'], [])
            self.assertEqual([r['id'] for r in found['items']], [old['id']])
            self.assertEqual(found['items'][0]['matched_by'], ['keyword'])
            models.assert_not_called()
        with patch.object(search, 'models', side_effect=ValueError('offline')):
            self.assertNotIn(old['id'], search.recall(self.settings, '喜欢水')['context'])

    def test_entries_skip_models_in_mixed_search_and_clean_legacy_vectors(self):
        from unittest.mock import Mock
        entry = store.create(self.db, store.ENTRY, '', '共同词 常驻正文')
        card = store.create(self.db, '信息卡', '卡片', '共同词 信息卡正文')
        with store.connect(self.db, write=True) as db:
            db.execute('DROP TRIGGER companion_skip_entry_vector')
            db.execute('INSERT INTO companion_search_vector VALUES (?,1,?,0,?)', (entry, 'p', b'old'))
            db.execute('UPDATE companion_material SET title=? WHERE id=?', ('旧标题', entry))
        store.setup(self.db)
        embed = Mock(dimension=1)
        embed.documents.return_value = [[1.0]]
        embed.query.return_value = {'embedding': [1.0]}
        rerank = Mock(side_effect=lambda q, docs: {d['ref']: 0.9 for d in docs})
        with patch.object(search, 'models', return_value=('p', embed, rerank)):
            result = search.search(self.settings, '共同词', kinds=store.MATERIAL_KINDS)
            hits = {item['id']: item for item in result['items']}
            self.assertEqual(result['warnings'], [])
            self.assertEqual(hits[entry]['matched_by'], ['keyword'])
            self.assertIsNone(hits[entry]['relevance'])
            self.assertIn('semantic', hits[card]['matched_by'])
            embed.documents.assert_called_once_with(['卡片\n共同词 信息卡正文'])
            self.assertEqual({doc['ref'][0] for doc in rerank.call_args.args[1]}, {card})
            self.assertNotIn(entry, {r['id'] for r in search.search(self.settings, '其他话题', kinds=store.MATERIAL_KINDS)['items']})
        with store.connect(self.db, write=True) as db:
            db.execute('INSERT INTO companion_search_vector VALUES (?,1,?,0,?)', (entry, 'p', b'late'))
            self.assertEqual(list(row[0] for row in db.execute('SELECT id FROM companion_search_vector')), [card])
        self.assertEqual(store.read(self.db, entry)['title'], '')
        self.assertEqual(store.update(self.db, entry, 1, content='改过的正文')['revision'], 2)
        self.assertEqual([d['field'] for d in store.history(self.db, entry)['changes']], ['content'])
        self.assertEqual(store.restore(self.db, entry, 1, 2)['revision'], 3)
        self.assertEqual(store.entry_memories(self.db), ['共同词 常驻正文'])

    def test_upgrades_existing_check_constraint_and_keeps_material_revisions(self):
        import sqlite3
        dbfile = Path(self.folder.name) / 'existing.db'
        with sqlite3.connect(dbfile) as db:
            db.executescript(store.SCHEMA.replace("'条目记忆','信息卡'", "'信息卡'") + store.VECTOR_TRIGGER)
            db.execute("INSERT INTO companion_material VALUES ('ref-1','长期资料','原题','原文',3,'key','hash','source')")
            db.execute("INSERT INTO companion_material_history(id,revision,title,content,summary) VALUES ('ref-1',2,'旧题','旧文','')")
        store.setup(dbfile)
        store.setup(dbfile)
        self.assertEqual(store.read(dbfile, 'ref-1')['revision'], 3)
        self.assertEqual(store.history(dbfile, 'ref-1')['selected_revision'], 2)
        store.create(dbfile, store.ENTRY, '周末', '周六有空')
        self.assertEqual(store.entry_memories(dbfile), ['周六有空'])

    def test_admin_read_update_and_conflicting_revision(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from serein_library.api import routes
        app = FastAPI()
        app.include_router(routes(self.settings, []))
        client = TestClient(app, base_url='http://testserver/v1/library/')
        for kind in store.CATEGORIES:
            body = '  第一段。\n\n' + ('保留这行，逐字读回。\n' * 900) + '\n旧约定\n'
            draft = dict(kind=kind, title='示例', content=body, request_id=kind)
            created = client.post('materials', json=draft).json()
            self.assertEqual(created, client.post('materials', json=draft).json())
            path = 'materials/' + created['id']
            item = client.get(path).json()
            self.assertEqual(body, item['content'])
            edit = client.patch(path, json=dict(expected_revision=item['revision'], old_text='旧约定', new_text='新约定'))
            self.assertEqual(edit.json()['revision'], 2)
            with self.assertRaisesRegex(ValueError, '重读'):
                client.patch(path, json=dict(expected_revision=1, content='并发覆盖'))
            self.assertEqual(client.get(path).json()['content'], body.replace('旧约定', '新约定'))

    def material_server(self):
        from mcp.server.fastmcp import FastMCP
        from serein_library.api import register
        server = FastMCP('test materials')
        register(server, self.settings)
        return server

    def test_admin_deletion_checks_revision_and_removes_only_the_selected_material(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from serein_library.api import routes
        app = FastAPI()
        app.include_router(routes(self.settings, []))
        client = TestClient(app)
        for kind in store.CATEGORIES:
            with self.subTest(kind=kind):
                item = store.create(self.db, kind, '测试', '原始正文', source_id=kind)
                url = '/v1/library/materials/' + item
                keep = store.create(self.db, kind, '同名', '单独保留')
                store.update(self.db, item, 1, content='编辑后的正文')
                with store.connect(self.db, write=True) as db:
                    db.execute('INSERT INTO companion_material_origin VALUES (?,?)', (item, '迁入时的摘要'))
                    db.execute('INSERT INTO companion_material_summary VALUES (?,?)', (item, '摘要'))
                    db.execute('INSERT INTO companion_material_source VALUES (?,1,?)', (item, 'hash'))
                    db.execute('INSERT INTO companion_search_vector VALUES (?,2,?,0,?)', (item, 'p', b'vec'))
                self.assertEqual(client.delete(url).status_code, 422)
                def remove(revision):
                    return client.request('DELETE', url, json={'expected_revision':revision})
                self.assertEqual(remove(1).status_code, 409)
                self.assertIn(item, [r['id'] for r in store.catalog(self.db)])
                self.assertEqual(remove(2).json(), {'id':item, 'deleted':True})
                self.assertEqual(remove(2).json(), {'id':item, 'deleted':False})
                with self.assertRaises(store.SourceUnavailable):
                    store.read(self.db, item)
                with self.assertRaises(store.RemovedImport):
                    store.create(self.db, kind, '测试', '原始正文', source_id=kind)
                with store.connect(self.db, write=True) as db:
                    # A pending embedding from before deletion finishes after the admin request.
                    db.execute('INSERT INTO companion_search_vector VALUES (?,2,?,0,?)', (item, 'p', b'late'))
                    for table in ('companion_search_vector', 'companion_material_source',
                                  'companion_material_summary', 'companion_material_origin'):
                        self.assertFalse(db.execute(f'SELECT 1 FROM {table} WHERE id=?', (item,)).fetchone())
                self.assertNotIn(item, [r['id'] for r in store.catalog(self.db)])
                self.assertEqual(store.read(self.db, keep)['content'], '单独保留')

    def test_aru_card_workflow_rejects_stale_and_misspelled_edits(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        server = self.material_server()

        def call(name, **data):
            return asyncio.run(server.call_tool(name, data))[1]

        catalog = {tool.name: tool for tool in asyncio.run(server.list_tools())}
        self.assertEqual(set(catalog), {'list_materials', 'search_library', 'open_memory_source',
                                       'write_information_card', 'write_long_term_reference', 'update_long_term_reference'})
        self.assertFalse(catalog['write_information_card'].inputSchema['additionalProperties'])
        card = call('write_information_card', subject='小花园', content='薄荷')
        self.assertEqual(call('write_information_card', subject='小花园', content='薄荷'), card)
        barrier = Barrier(2)

        def edit(herb):
            original = call('open_memory_source', **card)
            barrier.wait(timeout=10)
            body = original['content'] + '、' + herb
            try:
                call('write_information_card', subject=original['title'], content=body, cardId=original['cardId'])
            except Exception as exc:
                if '重读' not in str(exc):
                    raise
                return None
            return body

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(edit, ['紫苏', '迷迭香']))
        self.assertEqual(results.count(None), 1)
        latest = call('open_memory_source', **card)
        self.assertIn(latest['content'], results)
        with self.assertRaises(Exception):
            call('write_information_card', subject='新标题', content='误拼标识', cardID=latest['cardId'])
        with self.assertRaisesRegex(Exception, '先用'):
            call('write_information_card', subject='新标题', content='没有先读', cardId=card['id'])
        with self.assertRaisesRegex(Exception, '先用'):
            call('update_long_term_reference', content='误用标识', reference=latest['cardId'])
        self.assertEqual(len(call('list_materials')['items']), 1)

    def test_material_history_is_bounded_and_restores_without_overwriting_edits(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from serein_library.api import routes
        app = FastAPI()
        app.include_router(routes(self.settings, []))
        client = TestClient(app)
        server = self.material_server()

        def call(name, **args):
            return asyncio.run(server.call_tool(name, args))[1]

        for kind in store.CATEGORIES:
            with self.subTest(kind=kind):
                doc = store.create(self.db, kind, '标题甲', '甲\n乙\n')
                url = '/v1/library/materials/' + doc
                first = client.get(url + '/history').json()
                self.assertEqual((first['versions'], first['selected_revision']), ([], None))
                if kind == '长期资料':
                    with store.connect(self.db, write=True) as db:
                        db.execute('INSERT INTO companion_material_origin VALUES (?,?)', (doc, '迁入摘要'))
                    store.update(self.db, doc, 1, title='标题乙', content='甲\n丙\n', summary='')
                else:
                    handle = call('open_memory_source', id=doc)['cardId']
                    call('write_information_card', cardId=handle, subject='标题乙', content='甲\n丙\n')
                diff = client.get(url + '/history').json()
                fields = {d['field']:(d['before'], d['after']) for d in diff['changes']}
                self.assertEqual(fields['content'], ('乙\n', '丙\n'))
                self.assertEqual(fields['title'], ('标题甲', '标题乙'))
                if kind == '长期资料':
                    self.assertEqual(fields['summary'], ('迁入摘要',''))
                self.assertEqual((diff['selected_revision'], diff['current_revision']), (1, 2))
                store.update(self.db, doc, 2, content='甲\n丙\n')
                store.update(self.db, doc, 2, content='第三稿')
                def restore(target, expected):
                    return client.post(f'{url}/history/{target}', json={'expected_revision':expected})
                self.assertEqual(restore(1, 2).status_code, 409)
                self.assertEqual(restore(1, 3).json()['revision'], 4)
                self.assertFalse(client.get(url+'/history/1').json()['changes'])
                with store.connect(self.db) as db:
                    restored = db.execute('SELECT title,content FROM companion_material WHERE id=?',(doc,)).fetchone()
                    self.assertEqual(tuple(restored), ('标题甲', '甲\n乙\n'))
                    if kind == '长期资料':
                        self.assertEqual(db.execute('SELECT summary FROM companion_material_summary WHERE id=?',
                                                    (doc,)).fetchone()[0], '迁入摘要')
                self.assertEqual(restore(3, 4).json()['revision'], 5)
                for rev in range(5, 10):
                    store.update(self.db, doc, rev, content=f'正文{rev}')
                kept = client.get(url+'/history').json()['versions']
                self.assertEqual([entry['revision'] for entry in kept], [9,8,7,6,5])
                self.assertEqual(client.get(url+'/history/4').status_code, 404)
                self.assertEqual(restore(4, 10).status_code, 404)
                store.delete(self.db, doc, 10)
                self.assertEqual(client.get(url+'/history').status_code, 404)
                with store.connect(self.db) as db:
                    self.assertFalse(db.execute('SELECT 1 FROM companion_material_history WHERE id=?',(doc,)).fetchone())

    def test_reference_summary_paging_import_alias_and_external_revision(self):
        from serein_library.aru_tools import PAGE_CHARS
        server = self.material_server()

        def call(name, **data):
            return asyncio.run(server.call_tool(name, data))[1]

        body = '甲' * PAGE_CHARS + '第二页'
        ref = call('write_long_term_reference', title='随笔', content=body, summary='原摘要')
        partial = call('open_memory_source', **ref, page=2, query='第二页')
        self.assertEqual((partial['content'], partial['matchedPages']), ('第二页', [2]))
        self.assertNotIn('reference', partial)
        full = call('open_memory_source', **ref)
        self.assertEqual(full['content'], body)
        call('update_long_term_reference', reference=full['reference'], content=body, summary='新摘要')
        observed = call('open_memory_source', id=full['reference'])
        self.assertEqual(observed['summary'], '新摘要')
        self.assertNotEqual(observed['reference'], full['reference'])
        store.update(self.db, ref['id'], 2, title='管理员改了标题')
        with self.assertRaisesRegex(Exception, '重读'):
            call('update_long_term_reference', reference=observed['reference'], content='旧稿')
        current = call('open_memory_source', **ref)
        call('update_long_term_reference', reference=current['reference'], content='修订正文')
        saved = call('open_memory_source', **ref)
        self.assertEqual((saved['title'], saved['summary']), ('管理员改了标题', '新摘要'))

        uid = '12345678-1234-4012-8000-abcdef000000'
        original = store.create(self.db, '信息卡', '旧卡', '旧正文', source_id='aru-card-' + uid)
        self.assertEqual(call('open_memory_source', id='memory_event:' + uid.upper())['id'], original)
        self.assertEqual(call('open_memory_source', id='card:12345678')['id'], original)
        store.create(self.db, '信息卡', '同前缀的卡', '另一个正文', source_id='aru-card-' + uid[:-1] + '1')
        with self.assertRaisesRegex(Exception, '未唯一'):
            call('open_memory_source', id='card:12345678')

        opaque = 'mem_9876543210abcdef9876543210ab'
        card = store.create(self.db, '信息卡', '迁入的卡', '现行卡片', source_id='aru-card-' + opaque)
        self.assertEqual(call('open_memory_source', id='memory_event:' + opaque)['id'], card)
        with self.assertRaisesRegex(Exception, '未唯一'):
            call('open_memory_source', id='memory_event:' + opaque.upper())

        imported = store.create(self.db, '长期资料', '从前写的', '原文', source_id='aru-reference-' + uid)
        with store.connect(self.db, write=True) as db:
            db.executescript("""
                CREATE TABLE raw_events(id, event_hash, source, session_id);
                CREATE TABLE aru_scope(session, allowed);
            """)
            db.execute('INSERT INTO companion_material_origin VALUES (?,?)', (imported, '迁入的摘要'))
        doc = call('open_memory_source', id='memory_reference_doc:' + uid)
        self.assertEqual((doc['id'], doc['summary']), (imported, '迁入的摘要'))
        call('update_long_term_reference', reference=doc['reference'], content=doc['content'], summary='')
        self.assertEqual(store.read(self.db, imported)['imported_summary'], '迁入的摘要')
        self.assertEqual(call('open_memory_source', id=imported)['summary'], '')

    def test_search_hits_have_one_open_action_and_expand_current_evidence(self):
        from serein.core.store import Store, encode
        self.settings.database = Path(self.folder.name) / 'native.db'
        path = self.settings.database
        with Store(path) as native:
            db = native.conn
            db.executescript("""
                CREATE TABLE raw_events(id INTEGER PRIMARY KEY,source,session_id,source_event_id,role,
                    text,event_hash,created_at,metadata_json);
                CREATE TABLE aru_scope(session PRIMARY KEY, allowed);
                CREATE TABLE aru_original(source,session,mid,role,text,stamp,seq);
                INSERT INTO aru_scope VALUES('window',1);
            """)
            native.create('one', 'event', '旧花园', '花园里种薄荷。')
            native.create('two', 'scene', '花园日记', '花园里下雨了。')
            for number, role, body in [(2, 'assistant', '花园种薄荷。'), (1, 'user', '花园种什么？')]:
                mid = str(number)
                db.execute('INSERT INTO raw_events VALUES(?,?,?,?,?,?,?,?,?)',
                           (number, 'aru', 'window', mid, role, body, mid, '2025-01-01T00:00:00Z', '{}'))
                db.execute('INSERT INTO aru_original VALUES(?,?,?,?,?,?,?)',
                           ('aru', 'window', mid, role, body, number, number))
                src = native.add_source(encode(['aru', 'window', mid]), body)
                native.bind('one', src)
        store.setup(path)
        card = store.create(path, '信息卡', '花园卡', '花园信息')
        ref = store.create(path, '长期资料', '花园书', '花园资料')
        server = self.material_server()

        def call(tool, **args):
            return asyncio.run(server.call_tool(tool, args))[1]

        class Embed:
            dimension = 1
            def documents(self, texts):
                return [[1.] for _ in texts]
            def query(self, text):
                return {'embedding': [1.]}

        def rerank(query, docs):
            return {item['ref']: .95 if item['ref'][0] == 'event:one' else .7 for item in docs}

        with patch.object(search, 'models', return_value=('test', Embed(), rerank)):
            hits = call('search_library', query='花园')['items']
            self.assertEqual({h['id'] for h in hits}, {'event:one', 'scene:two', 'raw:1', 'raw:2', card, ref})
            self.assertEqual([h['id'] for h in hits if 'opened' in h], ['event:one'])
            for hit in hits:
                action = hit['open']
                self.assertEqual(action, {'name':'open_memory_source', 'arguments':{'id':hit['id']}})
                doc = call(action['name'], **action['arguments'])
                self.assertIn(hit['passage'], doc['content'])
                if 'opened' in hit:
                    self.assertEqual(doc, hit['opened'])
                    self.assertEqual([(x['id'], x['speaker'], x['content']) for x in doc['evidence']],
                                     [('raw:1', '主人', '花园种什么？'), ('raw:2', '顾守', '花园种薄荷。')])
            self.assertEqual(call('open_memory_source', id='aru:window:1'), call('open_memory_source', id='raw:1'))
            self.assertEqual(call('open_memory_source', id='scene:two')['evidence'], [])
            with store.connect(path, write=True) as db:
                db.execute("UPDATE aru_original SET text='改过的原话' WHERE mid='1'")
            for ident in ('event:one', 'raw:1'):
                with self.assertRaisesRegex(Exception, '重新搜索'):
                    call('open_memory_source', id=ident)
            self.assertNotIn('event:one', {h['id'] for h in call('search_library', query='花园')['items']})
            with store.connect(path, write=True) as db:
                db.execute('UPDATE aru_scope SET allowed=0')
            with self.assertRaisesRegex(Exception, '重新搜索'):
                call('open_memory_source', id='raw:2')
            with Store(path) as native:
                native.set_lifecycle('two', 'archived')
            with self.assertRaisesRegex(Exception, '重新搜索'):
                call('open_memory_source', id='scene:two')

        with patch.object(search, 'models', return_value=('test', Embed(), lambda q, docs: {
                d['ref']: .1 for d in docs})):
            hits = call('search_library', query='花园', kind='信息卡')['items']
            self.assertEqual(len(hits), 1)
            self.assertIn('open', hits[0])
            self.assertNotIn('opened', hits[0])

    def test_index_only_uses_current_text_and_injects_at_document_granularity(self):
        class Embed:
            dimension = 2
            def documents(self,texts):
                return [[1.,0.] if '柑橘' in t else [0.,1.] for t in texts]
            def query(self,q):
                return {'embedding':[1.,0.]}
        def rerank(q,docs):
            return {x['ref']:float('柑橘' in x['body']) for x in docs}
        prefix = '正文\n' * 620
        card = store.create(self.db,'信息卡','水果',prefix+'柑橘','card')
        ref = store.create(self.db,'长期资料','手册',prefix+'柑橘摘录','ref')
        with patch.object(search,'models',return_value=('profile',Embed(),rerank)):
            q='哪种果子'
            result = search.search(self.settings,q,kinds=store.CATEGORIES,limit=2,automatic=True)
            by_id = {x['id']:x for x in result['items']}
            self.assertEqual(by_id[card]['passage'],prefix+'柑橘')
            self.assertIn('柑橘摘录',by_id[ref]['passage'])
            self.assertNotEqual(by_id[ref]['passage'],prefix+'柑橘摘录')
            self.assertEqual(by_id[card]['matched_by'],['semantic'])
            store.update(self.db,card,1,content='新资料')
            after=search.search(self.settings,q,kinds=store.CATEGORIES,limit=2,automatic=True)
            self.assertEqual([x['id'] for x in after['items']],[ref])
            recalled = search.recall(self.settings, q)
            self.assertEqual(recalled['titles'], 2)
            self.assertIn('open_memory_source', recalled['context'])
            labels = [line for line in recalled['context'].splitlines() if 'Serein ' in line and line.startswith('[')]
            self.assertEqual(labels, ['[Serein 资料目录]', '[/Serein 资料目录]', '[Serein 命中资料]', '[/Serein 命中资料]'])

        def delete_during_rerank(q, docs):
            store.delete(self.db, ref, 1)
            return rerank(q, docs)
        with patch.object(search, 'models', return_value=('profile', Embed(), delete_during_rerank)):
            recalled = search.recall(self.settings, q)
            self.assertEqual((recalled['titles'], recalled['count']), (1, 0))
            self.assertNotIn(ref, recalled['context'])


def test_fresh_service_initializes_enabled_library(tmp_path, monkeypatch):
    from serein.bootstrap import initialize
    from serein.config import Settings

    monkeypatch.setenv("SEREIN_COMPANION_LIBRARY", "1")
    settings = Settings(database=tmp_path / "fixture.db", writable=True)
    initialize(settings)
    assert store.catalog(settings.database) == []
    card_id = store.create(settings.database, "信息卡", "花园", "种了薄荷。")
    initialize(settings)
    assert store.read(settings.database, card_id)["content"] == "种了薄荷。"
    with store.connect(settings.database) as db:
        assert [row[0] for row in store.sources(db, ("信息卡", "事件", "原文"))] == [card_id]


if __name__=='__main__':
    unittest.main()


def test_private_records_and_their_evidence_are_scoped_before_search_and_on_direct_read(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from mcp.server.fastmcp import FastMCP
    from serein.core.store import Store
    from serein_library import api
    import json
    import pytest

    path = tmp_path / 'audiences.db'
    with Store(path) as native:
        native.create('owner-event', 'event', '海边·私密', '海边的私密事件')
        native.create('public-event', 'event', '海边·天气', '海边有风')
        native.conn.executescript("""
            CREATE TABLE raw_events(id INTEGER PRIMARY KEY,source,session_id,source_event_id,role,
                text,event_hash,created_at,metadata_json);
            CREATE TABLE aru_scope(session PRIMARY KEY, allowed);
            CREATE TABLE aru_original(source,session,mid,role,text,stamp,seq);
            INSERT INTO aru_scope VALUES('s',1);
            INSERT INTO raw_events VALUES(1,'aru','s','m','user','海边的私密原文','h','2025-01-01T00:00:00Z','{}');
            INSERT INTO aru_original VALUES('aru','s','m','user','海边的私密原文',1,1);
        """)
        native.bind('owner-event', native.add_source(json.dumps(['aru','s','m']), '海边的私密原文'))
    from serein.config import Settings
    settings = Settings(database=path, index=tmp_path/'index.db', writable=True)
    app = FastAPI()
    app.include_router(api.routes(settings, []))
    client = TestClient(app, base_url='http://testserver/v1/library/')
    server = FastMCP('test audiences')
    api.register(server, settings)
    def tool(name, **args):
        return asyncio.run(server.call_tool(name, args))[1]

    card, ref, entry = [store.create(path, kind, '海边·私密', '海边的私密' + kind) for kind in ('信息卡', '长期资料', store.ENTRY)]
    public = store.create(path, '信息卡', '海边·散步', '海边散步')
    public_entry = store.create(path, store.ENTRY, '', '海边有灯塔')
    identifiers = ('event:owner-event', card, ref, entry)
    def set_flag(identifier, value):
        assert client.put('privacy/' + identifier, json={'private': value}).json()['private'] is value
    for identifier in identifiers:
        assert client.get('privacy/' + identifier).json() == {'private': False}
        set_flag(identifier, True)
    assert client.put('privacy/raw:1', json={'private': True}).status_code == 404
    assert client.put('privacy/'+card, json={'private': 'false'}).status_code == 422
    # An ordinary content edit cannot clear the independent visibility setting.
    store.update(path, card, 1, content='海边的私密新版本')
    assert client.get('privacy/'+card).json()['private']

    owner_headers = {'X-Serein-Audience':'owner-direct'}
    assert client.get('entry-memories', headers=owner_headers).json()['items'] == ['海边的私密条目记忆','海边有灯塔']
    for headers in ({}, owner_headers):
        assert client.get('shared/entry-memories', headers=headers).json()['items'] == ['海边有灯塔']
    assert client.get('entry-memories').json()['items'] == ['海边有灯塔']
    assert {d['id'] for d in tool('list_materials')['items']} == {public}
    for ident in (*identifiers, card+'@1', 'raw:1', 'aru:s:m'):
        assert client.post('shared/open', json={'id':ident}).status_code == 404
        with pytest.raises(Exception):
            tool('open_memory_source', id=ident)
    with patch.object(api, 'owner_request', return_value=True):
        assert tool('open_memory_source', id='event:owner-event')['evidence'][0]['content'] == '海边的私密原文'
        assert tool('open_memory_source', id=card+'@1')['content'] == '海边的私密新版本'
    assert client.post('shared/open', json={'id':card,'ownerDirect':True}).status_code == 422

    class Embed:
        dimension = 1
        def documents(self, texts):
            assert all('私密' not in text for text in texts)
            return [[1.] for text in texts]
        def query(self, text):
            return {'embedding':[1.]}
    ranked = []
    def rerank(query, docs):
        ranked.extend(d['body'] for d in docs)
        return {d['ref']: .99 for d in docs}
    with patch.object(search, 'models', return_value=('test', Embed(), rerank)):
        from serein.recall.service import Recall
        # A stale selector can still return a once-visible event and an old menu.
        def select(engine, query, **opts):
            assert 'event:owner-event' in opts['exclude_ids']
            return {'selected_refs':['event:owner-event','event:public-event'], 'context':'私密目录'}
        with patch.object(Recall, 'run', select):
            events = client.post('shared/events', json={'query':'海边'}).json()
            assert events['selected_refs'] == ['event:public-event']
            assert '海边有风' in events['context'] and '私密' not in str(events)
        for endpoint in ('shared/recall', 'shared/search'):
            response = client.post(endpoint, json={'query':'海边'})
            assert response.is_success and '私密' not in response.text
            assert '海边' in response.text
        assert ranked and all('私密' not in d for d in ranked)
        assert {hit['id'] for hit in tool('search_library', query='海边')['items']} == {'event:public-event', public}
    for ident in identifiers:
        set_flag(ident, False)
    assert '海边的私密条目记忆' in client.get('shared/entry-memories').json()['items']
    for ident in (*identifiers, 'aru:s:m', 'raw:1', public_entry):
        assert client.post('shared/open', json={'id':ident}).is_success
    with store.connect(path, write=True) as db:
        db.execute('INSERT INTO companion_material_source VALUES (?,?,?)', (card, 1, 'h'))
    set_flag(card, True)
    assert client.post('shared/open', json={'id':'aru:s:m'}).status_code == 404
    assert client.get('privacy/event:owner-event').json() == {'private':False, 'related_private':True}
    assert client.post('shared/open', json={'id':'event:owner-event'}).status_code == 404
    assert client.post('shared/open', json={'id':'event:public-event'}).is_success
    set_flag(card, False)
    assert client.post('shared/open', json={'id':'event:owner-event'}).is_success


def test_aru_event_recollection_inserts_full_verified_replies(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from serein.api.gateway import routes as hook_routes
    from serein.config import Settings
    from serein.core.store import Store, encode
    from serein.recall.rendering import render
    from serein_library.api import routes
    from serein_library.event_recollections import event_recollections
    from serein_library.privacy import flag

    settings = Settings(database=tmp_path/'recall.db', index=tmp_path/'index.db')
    question = '你还记得那时候的花园吗？'
    answer = '那天的花园很特别。' * 150 + '最后一句也要保留。'
    with Store(settings.database) as native:
        db = native.conn
        db.executescript("""
            CREATE TABLE raw_events(id INTEGER PRIMARY KEY,source,session_id,source_event_id,role,
                                    text,event_hash,created_at,metadata_json);
            CREATE TABLE aru_scope(session PRIMARY KEY, allowed);
            CREATE TABLE aru_original(source,session,mid,role,text,stamp,seq);
            CREATE TABLE aru_reply_link(session,answer_mid,question_mid);
            INSERT INTO aru_scope VALUES('s',1);
            INSERT INTO aru_reply_link VALUES('s','a','q');
        """)
        for mid, role, text in [('q', 'user', question), ('a', 'assistant', answer)]:
            seq = 1 if role == 'user' else 2
            db.execute("INSERT INTO aru_original VALUES('aru','s',?,?,?,?,?)", (mid,role,text,seq,seq))
            db.execute("INSERT INTO raw_events VALUES(?,'aru','s',?,?,?,?,?,?)",
                       (seq,mid,role,text,mid,'2026-01-01','{}'))
        hits = []
        for key in ('garden', 'spring'):
            kind = 'event'
            native.create(key, kind, key, '花园的回忆。')
            native.bind(key, native.add_source(encode(['aru','s','q']), question))
            hits.append({'id':key, 'kind':kind, 'object':{'document':native.read(key)}})
        # A private event can own the answer even when the recalled event only binds the question.
        native.create('secret', 'event', '私密事件', '私密内容')
        native.bind('secret', native.add_source(encode(['aru','s','a']), answer))

    result = render(hits, body_char_limit=460)
    result['selected_refs'] = [card['id'] for card in result['cards']]
    app = FastAPI()
    app.include_router(hook_routes(SimpleNamespace(recall=lambda *args, **kwargs: result), []))
    app.include_router(routes(settings, []))
    client = TestClient(app)
    hook = client.post('/api/hook/recall', json={'query':'花园', 'with_evidence_positions':True}).json()
    def owner(visible):
        return event_recollections(settings, hook['cards'], '花园', visible, hook_context=hook['additional_context'])

    block = owner([])
    assert block.startswith('[Serein Gateway Full Recall]')
    assert block.count(answer) == block.count(question) == 1
    assert '与《garden》共用同一轮原话' in block
    assert block.index(question) < block.index(answer) < block.index('[/memory_event]')
    assert 'original_message' not in owner([question+'\n\n<sent_at 2026-01-01 10:00>', answer])
    with patch('serein.application.Services.recall', return_value=result):
        def shared():
            return client.post('/v1/library/shared/events', json={'query':'花园','visible':[]}).json()['context']
        assert answer in shared()
        flag(settings.database, 'event:secret', True)
        assert answer not in shared()
        assert answer in owner([])
    with Store(settings.database) as native:
        native.conn.execute('UPDATE aru_scope SET allowed=0')
    assert owner([]) == ''

    with Store(settings.database) as native:
        db = native.conn
        db.execute('UPDATE aru_scope SET allowed=1')
        db.execute("UPDATE raw_events SET source='polaris'")
        db.execute("UPDATE aru_original SET source='polaris'")
        db.execute("UPDATE sources SET source_key=json_set(source_key, '$[0]', 'polaris')")
        db.executescript("""
            CREATE TABLE polaris_bindings(room,source,session,mid,version);
            INSERT INTO polaris_bindings VALUES('s','polaris','s','q','1'),('s','polaris','s','a','2');
        """)
    assert 'id="polaris:s:a"' in owner([])
    with Store(settings.database) as native:
        native.conn.execute("DELETE FROM polaris_bindings WHERE mid='a'")
    assert answer not in owner([])
