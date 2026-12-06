"""Serein HTTP and MCP entry points sharing one canonical read/write implementation."""
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from . import privacy, store
from .aru_tools import open_source, register_aru_tools
from .search import KINDS, STRONG_RELEVANCE, recall, search

SearchKind = Literal['信息卡','长期资料','事件','原文']


class Payload(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Source(Payload):
    id: str


class PrivacyChange(Payload):
    private: StrictBool


class OpenSource(Source):
    page: int | None = Field(default=None, ge=1)
    query: str | None = None


class New(Payload):
    kind: Literal['条目记忆','信息卡','长期资料']
    title: str = ''
    content: str
    request_id: str


class ExpectedRevision(Payload):
    expected_revision: int = Field(ge=1)


class Change(ExpectedRevision):
    title: str | None = None
    content: str | None = None
    old_text: str | None = None
    new_text: str | None = None


class EntryImport(Payload):
    entries: list[str]


class Query(Payload):
    query: str = Field(min_length=1, max_length=16000)
    kind: Literal['条目记忆','信息卡','长期资料','事件','原文'] | None = None
    limit: int = Field(default=10, ge=1, le=30)


class EventQuery(Query):
    visible: list[str] | None = Field(default=None, max_length=8)


def new(settings, data):
    if data.kind != store.ENTRY and not data.title.strip():
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail="请填写资料标题")
    i = store.create(settings.database,data.kind,data.title,data.content,data.request_id)
    return {k:v for k,v in store.read(settings.database,i).items() if k != 'content'}


def change(settings, i, data):
    return store.update(settings.database,i,data.expected_revision,**data.model_dump(exclude={'expected_revision'}))


def find(settings, data, default_kinds=KINDS):
    return search(settings,data.query,kinds=[data.kind] if data.kind else default_kinds,limit=data.limit)


def search_with_open_actions(settings, query, kind, limit, *, shared):
    result = search(settings, query, kinds=[kind] if kind else KINDS, limit=limit, shared=shared)
    selected = getattr(settings, 'mcp_tools', None)
    if selected is not None and 'open_memory_source' not in selected:
        return result
    verified = []
    for hit in result['items']:
        # A concurrent edit or backup can invalidate the passage or its evidence.
        try:
            doc = open_source(settings.database, hit['id'])
        except store.SourceUnavailable:
            continue
        if 'revision' in hit:
            edit_handle = doc.get('cardId') or doc.get('reference')
            if edit_handle != f"{hit['id']}@{hit['revision']}":
                continue
        if hit['title'] != doc['title'] or hit['passage'] not in doc['content']:
            continue
        verified.append((hit, doc))
    # Take one fresh privacy snapshot after opening all candidates so a flag
    # changed during the search also applies to the first hit and its evidence.
    hidden = privacy.current_hidden_ids(settings.database) if shared and verified else None
    items = []
    for hit, doc in verified:
        if hidden is not None:
            doc = privacy.shared_document(doc, hidden)
            if doc is None:
                continue
        hit['open'] = {'name': 'open_memory_source', 'arguments': {'id': hit['id']}}
        if not items and hit['relevance'] is not None and hit['relevance'] >= STRONG_RELEVANCE:
            hit['opened'] = doc
        items.append(hit)
    return {**result, 'items': items}


def shared_open(settings, data):
    try:
        return open_source(settings.database, data.id, page=data.page, query=data.query, shared=True)
    except (store.SourceUnavailable, ValueError):
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="来源不可用") from None


def visible_events(settings, identifiers, chars=460):
    # Native recall chooses the candidates. Never copy an unfiltered Arc menu,
    # diagnostic pool or evidence block into a shared turn.
    cards, blocks = [], []
    for ident in identifiers:
        if not ident.startswith(('event:', 'scene:')):
            continue
        try:
            doc = open_source(settings.database, ident, shared=True)
        except store.SourceUnavailable:
            continue
        text = doc['content'][:chars]
        quotes = [r['speaker']+'：'+r['content'][:1000] for r in doc['evidence'][:2]]
        cards.append({'id':doc['id'], 'title':doc['title'], 'body':text, 'revision':doc['revision']})
        blocks.append('\n'.join(['这是此时，你脑中浮现起的记忆。相关才提及，不要复述。', doc['title'], text, *quotes]))
    return {'context':'\n\n'.join(blocks), 'cards':cards, 'selected_refs':[c['id'] for c in cards],
            'context_block_sizes':[len(b) for b in blocks]}


def routes(settings, auth, *, initialize=True):
    from fastapi import APIRouter, Header, HTTPException
    if initialize:
        store.setup(settings.database)
    router = APIRouter(prefix='/v1/library', dependencies=auth)

    @router.get('/privacy/{identifier}')
    def read_privacy(identifier: str):
        try:
            return privacy.flag(settings.database, identifier)
        except store.SourceUnavailable as exc:
            raise HTTPException(404, detail=str(exc)) from exc

    @router.put('/privacy/{identifier}')
    def set_privacy(identifier: str, data: PrivacyChange):
        try:
            return privacy.flag(settings.database, identifier, data.private)
        except store.SourceUnavailable as exc:
            raise HTTPException(404, detail=str(exc)) from exc

    # These endpoints only return data suitable for a shared audience. Keeping a
    # distinct route makes rolling upgrades fail closed against older servers.
    @router.get('/shared/entry-memories')
    def shared_entries():
        return {'items': store.entry_memories(settings.database, shared=True)}

    @router.post('/shared/recall')
    def shared_recall(data: Query):
        return recall(settings, data.query, shared=True)

    @router.post('/shared/events')
    def shared_event_recall(data: EventQuery):
        from serein.application import Services
        result = Services(settings).recall(data.query, shared_audience=True,
            method='semantic' if data.visible is not None else None, mode='surface',
            min_cosine=.5, limit=3, user_utterance=True, body_char_limit=460, use_passages=True)
        if data.visible is not None:
            from .event_recollections import event_recollections
            return {'context': event_recollections(settings, result['cards'], data.query, data.visible, shared=True)}
        return visible_events(settings, result['selected_refs'])

    @router.post('/shared/search')
    def shared_search(data: Query):
        return search_with_open_actions(settings, data.query, data.kind, data.limit, shared=True)

    @router.post('/shared/open')
    def open_shared(data: OpenSource):
        return shared_open(settings, data)

    @router.get('/materials')
    def listing():
        return {'items':store.catalog(settings.database, include_entries=True)}

    @router.get('/entry-memories')
    def entries(x_serein_audience: str = Header(default='')):
        return {'items': store.entry_memories(settings.database, shared=x_serein_audience != 'owner-direct')}

    @router.post('/entry-memories/import')
    def import_entries(data: EntryImport):
        store.import_entry_memories(settings.database, data.entries)
        return {'imported': True}

    @router.post('/materials')
    def create(data: New):
        return new(settings,data)

    @router.get('/materials/{identifier}')
    def read(identifier: str):
        return store.read(settings.database,identifier)

    @router.patch('/materials/{identifier}')
    def update(identifier: str, data: Change):
        return change(settings,identifier,data)

    @router.delete('/materials/{identifier}')
    def remove(identifier: str, data: ExpectedRevision):
        try:
            return store.delete(settings.database, identifier, data.expected_revision)
        except store.RevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get('/materials/{identifier}/history')
    @router.get('/materials/{identifier}/history/{revision}')
    def history(identifier: str, revision: int | None = None):
        try:
            return store.history(settings.database, identifier, revision)
        except store.SourceUnavailable as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post('/materials/{identifier}/history/{revision}')
    def restore(identifier: str, revision: int, data: ExpectedRevision):
        try:
            return store.restore(settings.database, identifier, revision, data.expected_revision)
        except store.SourceUnavailable as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except store.RevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post('/source')
    def source(data: Source):
        category = '原文' if data.id.startswith('raw:') else '事件'
        with store.connect(settings.database) as db:
            for identifier, kind, title, content, _ in store.sources(db, [category]):
                if identifier == data.id:
                    return {'id':identifier, 'kind':kind, 'title':title, 'content':content}
        raise ValueError("来源已撤下或不存在")

    @router.post('/search')
    def lookup(data: Query):
        return find(settings,data, (*KINDS, store.ENTRY))

    @router.post('/recall')
    def automatic(data: Query, x_serein_audience: str = Header(default='')):
        return recall(settings,data.query, shared=x_serein_audience != 'owner-direct')

    return router


def owner_request(server):
    try:
        request = server.get_context().request_context.request
    except (ValueError, LookupError):
        return False
    return request is not None and request.headers.get('x-serein-audience') == 'owner-direct'


def register(server, settings, *, protect=True):
    from mcp.types import ToolAnnotations

    def list_materials() -> dict[str,Any]:
        """列出所有信息卡和长期资料的标题、类型及 ID。已有 ID 时直接用 Serein 的 open_memory_source。"""
        return {'items':store.catalog(settings.database, shared=not owner_request(server))}

    def search_library(query: str, kind: SearchKind | None=None, limit: int=10) -> dict[str,Any]:
        """搜索以往的事、聊天原话、信息卡和长期资料。只传 query 即可同时查关键词和语义；可用 kind 缩小范围。首条强相关结果的 opened 里有全文；够用就直接回答。想看其他某条时，照用该条 open 给出的 Serein MCP 工具名和参数。"""
        shared = not owner_request(server)
        return search_with_open_actions(settings, query, kind, limit, shared=shared)

    for fn in (list_materials, search_library):
        server.add_tool(fn, annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                                        idempotentHint=True, openWorldHint=False))

    register_aru_tools(server, settings, lambda: owner_request(server))
    if getattr(settings, 'mcp_tools', None) is None:
        original_list = server.list_tools

        async def list_current_tools():
            specialist_help = {
                'read_memory': '专用：读日记、叙事卷等原生对象或指定历史版本。普通 search_library 结果按该条的 open 打开。',
                'source_message_read': '专用：一次读多条原话、前后文或 source: 证据 ID。普通 search_library 结果按该条的 open 打开。',
            }
            visible = []
            for tool in await original_list():
                if tool.name in specialist_help:
                    tool = tool.model_copy(update={'description': specialist_help[tool.name]})
                visible.append(tool)
            return visible

        server.list_tools = list_current_tools
        server._setup_handlers()

    if protect:
        protect_catalog(server, settings)


def protect_catalog(server, settings):
    original_call = server.call_tool
    original_catalog = server.list_tools
    public_readers = {'open_memory_source', 'search_library', 'list_materials'}

    async def scoped_call(name, arguments):
        if name not in public_readers and not owner_request(server) and privacy.has_private(settings.database):
            raise ValueError("此工具需要已验证的本人私聊")
        return await original_call(name, arguments)

    async def scoped_catalog():
        tools = await original_catalog()
        if not owner_request(server) and privacy.has_private(settings.database):
            return [t for t in tools if t.name in public_readers]
        return tools

    server.call_tool, server.list_tools = scoped_call, scoped_catalog
    server._setup_handlers()
