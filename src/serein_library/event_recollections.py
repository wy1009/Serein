"""Aru gateway event evidence and rendering, against the caller's Serein database.

Layout and exchange selection follow aru_serein_bridge and aru_serein_turns.
All evidence is rechecked in one snapshot, including the other half of a reply.
"""
import json
import re

from serein.compat.originals import READABLE
from serein.core.store import Store
from serein.recall.germany.gateway import GatewayService, MEMORY_EVENT_END, event_evidence, render_memory_event
from serein.recall.dates import memory_dates
from serein.recall.rendering import render
from serein.compat.germany.raw_events import strip_raw_client_context
from .privacy import hidden_ids


def visible_text(text):
    return re.sub(r"\n\n<sent_at \d{4}-\d{2}-\d{2} \d{2}:\d{2}>\s*\Z", "", text.strip()).strip()


def render_event_exchanges(hook_context, native_cards, groups):
    """Attach complete exchanges at native renderer boundaries, never inside authored text."""
    def compact(verified):
        cards = [dict(event, original_messages=originals, shared_with=shared)
                 for event, originals, shared in verified]
        return GatewayService._render_hook_recall_additional_context(cards)

    # Stale cards invalidate the native layout. Render only the verified groups.
    if not hook_context or [g[0]["id"] for g in groups] != [c["id"] for c in native_cards]:
        return compact(groups)

    parts = []
    cursor = 0
    closing = "\n" + MEMORY_EVENT_END
    for i, (card, (_, originals, shared)) in enumerate(zip(native_cards, groups)):
        end = card.get("evidence_after")
        if type(end) is int and cursor < end <= len(hook_context) and hook_context.endswith(closing, cursor, end):
            # The native position is measured before we insert any messages.
            parts.append(hook_context[cursor:end - len(closing)])
            parts.extend(event_evidence(originals, shared))
            parts.append(MEMORY_EVENT_END)
            cursor = end
            continue
        clipped = card.get("evidence_clip")
        if (isinstance(clipped, list) and len(clipped) == 2
                and all(type(n) is int for n in clipped)
                and cursor <= clipped[0] <= clipped[1] <= len(hook_context)):
            parts.extend((hook_context[cursor:clipped[0]], compact(groups[i:])))
            cursor = clipped[1]
            break
        # Older Hook versions may supply a different envelope or no positions.
        return compact(groups)
    parts.append(hook_context[cursor:])
    return "\n".join(p.strip() for p in parts if p.strip())


def grams(text):
    parts = re.findall(r"[\u3400-\u9fff]+|[a-zA-Z0-9]+", text.lower())
    return {part[i:i+n] for part in parts for n in (2, 3, 4) for i in range(len(part)-n+1)}


def short_quote(text, focus, size=380):
    if len(text) <= size:
        return text

    def score(offset):
        return len(grams(text[offset:offset+size]) & focus)

    start = max(range(0, len(text), size//2), key=score)
    return ("…" if start else "") + text[start:start+size] + ("…" if start+size < len(text) else "")


def current_card(card, doc, limit):
    """Recheck native text projection, including passage offsets, before forwarding its context."""
    hit = {"id": doc["id"], "kind": doc["kind"], "object": {"document": doc}}
    if spans := card.get("source_spans"):
        text = doc["body_md"]
        hit["body_excerpt"] = {
            "text": "".join(text[s["start_offset"]:s["end_offset"]] for s in spans),
            "source_spans": spans, "input_tokens": card.get("reranker_input_tokens"),
        }
    try:
        current = render([hit], body_char_limit=limit)["cards"]
    except ValueError:
        return None
    if not current:
        return None
    fields = ("id", "source_kind", "title", "text", "date", "end_date", "started_at", "ended_at",
              "date_basis", "recorded_at", "local_start", "local_end", "timezone")
    if "source_kind" in card and any(current[0].get(name) != card.get(name) for name in fields):
        return None
    return current[0]


def evidence_card(row):
    speaker = "主人" if row["role"] == "user" else "顾守"
    return {"id": f"{row['source']}:{row['session']}:{row['mid']}", "source_kind": "raw",
            "title": speaker, "text": row["text"]}


def original(db, source, session, mid, hidden, tables):
    if source == 'polaris':
        if 'polaris_bindings' not in tables or not db.execute(
            'SELECT 1 FROM polaris_bindings WHERE source=? AND session=? AND mid=?',
            (source, session, mid),
        ).fetchone():
            return None
    row = db.execute(f"""SELECT o.*, r.id AS raw_id, r.text AS native_text FROM aru_original o
        JOIN (SELECT * FROM raw_events WHERE {READABLE}) r
          ON (r.source,r.session_id,r.source_event_id)=(o.source,o.session,o.mid)
        JOIN aru_scope a ON a.session=o.session AND a.allowed=1
        WHERE o.source=? AND o.session=? AND o.mid=? AND o.role=r.role""",
        (source, session, mid)).fetchone()
    if row and f"raw:{row['raw_id']}" not in hidden and row["native_text"] in (
        row["text"], strip_raw_client_context(row["text"])
    ):
        return row
    return None


def bound_originals(db, key, hidden, tables):
    refs = []
    for binding in db.execute("""SELECT s.source_key,s.content FROM sources s JOIN evidence_bindings b
            ON b.source_id=s.id WHERE b.document_id=? AND b.active=1""", (key,)):
        try:
            source, session, mid = json.loads(binding['source_key'])
        except (TypeError, ValueError):
            return []
        row = original(db, source, session, mid, hidden, tables)
        if not row or row['native_text'] != binding['content']:
            return []
        refs.append(row)
    return refs


def exchange(db, ranked, visible, hidden, tables):
    bound = {(r['source'], r['session'], r['mid']) for r in ranked}
    for ref in ranked:
        question = ref['role'] == 'user'
        source, session = ref['source'], ref['session']
        if source == 'aru' and 'aru_reply_link' in tables:
            anchor, other = ('question_mid','answer_mid') if question else ('answer_mid','question_mid')
            mids = db.execute(f'SELECT {other} FROM aru_reply_link WHERE session=? AND {anchor}=?',
                              (session, ref['mid']))
        elif source == 'polaris':
            # seq is the order on the currently projected branch. Never pair across a gap.
            mids = db.execute('SELECT mid FROM aru_original WHERE source=? AND session=? AND seq=?',
                              (source, session, ref['seq'] + (1 if question else -1)))
        else:
            continue
        role = 'assistant' if question else 'user'
        partners = [row for (mid,) in mids if (row := original(db, source, session, mid, hidden, tables)) and row['role'] == role]
        if len(partners) > 1:
            partners = [r for r in partners if (source, session, r['mid']) in bound]
        if len(partners) == 1:
            pair = (ref, partners[0]) if question else (partners[0], ref)
            if tuple(visible_text(r['text']) for r in pair) not in visible:
                return pair
    return ()


def event_recollections(settings, cards, query, visible, *, hook_context='', chars=460, shared=False):
    focus = grams(query)
    bodies = [visible_text(text) for text in visible]
    visible_pairs = set(zip(bodies, bodies[1:]))
    shared_exchanges = {}
    groups = []
    with Store(settings.database, read_only=True) as st, st.transaction():
        db = st.conn
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        hidden = hidden_ids(db) if shared and 'companion_private' in tables else set()
        for card in cards[:3]:
            ident = card['id']
            kind, _, key = ident.partition(':')
            if ident in hidden or kind not in ('event', 'scene'):
                continue
            doc = st.read(key)
            if not doc or doc['kind'] != kind or doc['metadata'].get('aru_import') or not st.surface_state(key)['can_surface']:
                continue
            if card.get('revision') and card['revision'] != doc['revision']:
                continue
            if not {'aru_original', 'aru_scope', 'raw_events'} <= tables:
                continue
            refs = bound_originals(db, key, hidden, tables)
            if not refs:
                continue
            native = current_card(card, doc, chars)
            if not native or (hook_context and not shared and 'source_kind' not in card):
                continue

            def rank(row):
                tokens = grams(row['text'])
                return (-len(tokens & focus) / (1 + len(tokens)/1200), row['session'], row['seq'], row['mid'])

            pair = exchange(db, sorted(refs, key=rank), visible_pairs, hidden, tables)
            originals = [evidence_card(row) for row in pair]
            ids = tuple(raw['id'] for raw in originals)
            shared_with = shared_exchanges.get(ids, '')
            if ids:
                shared_exchanges.setdefault(ids, doc['title'] or ident)
            excerpt = card.get('text', '').strip().strip('…')
            body = excerpt if excerpt and excerpt in doc['body_md'] else doc['body_md']
            event = native if shared else dict(id=ident, source_kind=kind, title=doc['title'][:90],
                                               text=short_quote(body, focus), **memory_dates(doc, kind))
            groups.append((event, [] if shared_with else originals, shared_with))

    if shared:
        # Shared turns may only contain verified event blocks, never unchecked Arc menus.
        blocks = [render_memory_event(dict(card, original_messages=originals, shared_with=other))
                  for card, originals, other in groups]
        return GatewayService._render_hook_recall_full_additional_context("\n\n".join(blocks))
    return render_event_exchanges(hook_context, cards, groups)
