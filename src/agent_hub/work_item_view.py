"""View helpers for work item responses (shared between Service and MCP server)."""

DETAIL_EVENT_KINDS = frozenset({'tool', 'activity'})
WORK_ITEM_MESSAGE_CHARS = 1000


def compact_work_item(item):
    """Keep each attempt's state, message and progress events; count tool/activity events instead.

    An attempt carries its newest 20 events, mostly tool calls and their output: one
    get_work_item reached ~140 KB. The dashboard and get_events keep the detail.
    """
    if not isinstance(item, dict) or not isinstance(item.get('attempts'), list):
        return item
    attempts, omitted_any = [], False
    for attempt in item['attempts']:
        events = attempt.get('events') if isinstance(attempt, dict) else None
        if not isinstance(events, list):
            attempts.append(attempt)
            continue
        kept, omitted = [], {}
        for event in events:
            kind = event.get('kind') if isinstance(event, dict) else None
            if kind in DETAIL_EVENT_KINDS:
                omitted[kind] = omitted.get(kind, 0) + 1
                continue
            data = event.get('data') if isinstance(event, dict) else None
            message = data.get('message') if isinstance(data, dict) else None
            if kind == 'message' and isinstance(message, str) and len(message) > WORK_ITEM_MESSAGE_CHARS:
                event = dict(event, data=dict(data, message=message[:WORK_ITEM_MESSAGE_CHARS], message_truncated=True))
            kept.append(event)
        compact = dict(attempt, events=kept)
        if omitted:
            compact['events_omitted'] = omitted
            omitted_any = True
        attempts.append(compact)
    result = dict(item, attempts=attempts)
    if omitted_any:
        result['events_hint'] = 'include_events=true 返回工具与活动事件；或用 get_events 分页读取'
    return result
