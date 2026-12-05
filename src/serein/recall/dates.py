"""Time metadata for memory cards; source-message bounds are not event occurrence claims."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo('Asia/Shanghai')


def _source_time(value):
    if not value:
        return ''
    try:
        stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return ''
    # Bridge's original naive message timestamps are UTC, as in FactEventStore.
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    text = str(value)
    if len(text) == 10:
        return stamp.date().isoformat()
    precision = 'seconds' if text[16:17] == ':' else 'minutes'
    return stamp.astimezone(LOCAL_TZ).isoformat(timespec=precision)


def memory_dates(document, kind):
    meta = document['metadata']
    if kind == 'event':
        start = _source_time(meta.get('source_started_at'))
        end = _source_time(meta.get('source_ended_at'))
        day = str(meta.get('local_date') or start[:10] or '')
        end_day = str(meta.get('local_end_date') or end[:10] or '')
        values = {'date': day, 'end_date': end_day,
                  'date_basis': 'source_messages' if day or start or end else '',
                  'started_at': start, 'ended_at': end}
        # Imported records may retain only local day/minute precision.
        if not start and day and meta.get('local_start_time'):
            values['local_start'] = f"{day} {meta['local_start_time']}"
        if not end and end_day and meta.get('local_end_time'):
            values['local_end'] = f"{end_day} {meta['local_end_time']}"
        if any(values.get(k) for k in ('started_at', 'ended_at', 'local_start', 'local_end')):
            values['timezone'] = 'Asia/Shanghai'
    else:
        day = str(meta.get('date') or meta.get('event_date') or '')
        values = {'date': day, 'date_basis': 'memory_date' if day else ''}
    if not any(values.get(k) for k in ('date', 'started_at', 'ended_at')):
        values = {'recorded_at': str(meta.get('created') or meta.get('created_at') or document.get('created_at') or '')}
    return {k: v for k, v in values.items() if v}


def date_lines(card):
    return [f'{key}: {card[key]}' for key in
            ('date', 'end_date', 'date_basis', 'started_at', 'ended_at',
             'local_start', 'local_end', 'timezone', 'recorded_at') if card.get(key)]


def _recall_bound(source_time, local_time, day):
    for value in (source_time, local_time, day):
        if not value:
            continue
        text = str(value)
        try:
            if len(text) == 10:
                return date.fromisoformat(text).isoformat(), ''
            stamp = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            continue
        clock = text[11:19]
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(LOCAL_TZ)
        precision = 'seconds' if len(clock) >= 8 and clock[5] == ':' else 'minutes'
        return stamp.date().isoformat(), stamp.time().isoformat(timespec=precision)
    return '', ''


def recall_date_lines(card):
    kind = card.get('source_kind')
    if kind not in ('event', 'scene'):
        return []
    start_day, start_time = _recall_bound(card.get('started_at'), card.get('local_start'), card.get('date'))
    end_day, end_time = _recall_bound(card.get('ended_at'), card.get('local_end'), card.get('end_date'))
    start = ' '.join(filter(None, (start_day, start_time)))
    end = ' '.join(filter(None, (end_day, end_time)))
    if start_day and start_day == end_day:
        end = end_time if end_time != start_time else ''
    bounds = ' 至 '.join(filter(None, (start, end)))
    if not bounds:
        return []
    label = '对话' if kind == 'event' else '记忆'
    return [label + ('时间' if start_time or end_time else '日期') + '：' + bounds]
