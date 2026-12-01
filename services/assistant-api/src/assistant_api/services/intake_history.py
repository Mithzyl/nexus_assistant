"""Select and serialize prior conversation evidence without changing saved messages."""
import json
import re

# Character budgets apply only to prior turns. Preserve task instructions, definitions,
# the explicit reply parent, and the best continuity candidate even at the soft limit.
TASK_INPUT_CHARACTER_BUDGET = 44000
HISTORICAL_MESSAGE_LIMIT = 300
_STOP_PHRASES = re.compile(r'多少|什么|怎么|如何|一下|这个|那个|可以|帮我|现在|目前|大概|大约|是否|请问')
_ANCHOR = re.compile(
    r'\d{1,4}(?:[:：./月年-]\d{1,2})+(?:日|号)?|[今明后]天|周[一二三四五六日天]|'
    r'[^\s，。；、：:]{1,12}(?:车站|机场|酒店|码头|广场|办公楼)|→|出发|到达|入住|途经|返程'
)


def history_terms(text):
    """Remove filler phrases before splitting so overlapping boundary bigrams cannot match."""
    from assistant_api.services.api_operations import search_terms
    return search_terms(_STOP_PHRASES.sub(' ', text))


def summarize_history_message(text):
    """Extract a short topic and distinct dated/place excerpts, never generating new facts."""
    parts = [p.strip() for p in re.split(r'[\n。；;]+', text) if p.strip()]
    excerpts = dict.fromkeys([parts[0][:76]] if parts else [])
    for part in parts:
        for match in _ANCHOR.finditer(part):
            excerpt = part[max(0, match.start()-12):match.end()+18].strip()
            if not any(excerpt in prior for prior in excerpts):
                excerpts[excerpt] = None
    # Sample the span of the original so the return date/location also have room.
    fragments = list(excerpts)
    if len(fragments) > 5:
        fragments = [fragments[round(i * (len(fragments)-1) / 4)] for i in range(5)]
    return ' … '.join(fragments)


def compact_business_reference(value):
    """Keep entity IDs, status, titles and times in their original nested relationships."""
    if isinstance(value, list):
        return [entry for item in value if (entry := compact_business_reference(item))]
    if not isinstance(value, dict):
        return None
    result = {}
    for key, child in value.items():
        if key.endswith('_ids') and isinstance(child, list):
            result[key] = [entry for entry in child if isinstance(entry, (str, int))]
        elif isinstance(child, (dict, list)):
            projected = compact_business_reference(child)
            if projected:
                result[key] = projected
        elif (key.endswith(('_id', '_at')) or key in {'id', 'at', 'label', 'title', 'version', 'revision', 'status', 'applied'}):
            result[key] = child
    return result


def model_task_payload(context):
    """Order stable fields first; fit ranked history around protected inputs and instructions."""
    first = ('operation_index', 'api_operations', 'components', 'decision_schema', 'card_schema', 'card_schema_uri',
             'catalog_feedback')
    last = ('memory_context', 'history', 'now', 'timezone', 'local_now', 'local_year', 'current_message')
    skip = {'api_flow', 'caller_workflow'}
    if 'text' in context and context['text'] == (context.get('current_message') or {}).get('text'):
        skip.add('text')
    payload = {key: context[key] for key in first if key in context}
    payload.update((k, v) for k, v in context.items() if k not in skip and k not in first and k not in last)
    payload.update((k, context[k]) for k in last if k in context)
    history = payload.get('history') or []
    if not history:
        return payload
    size = len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')))
    size += len((context.get('caller_workflow') or {}).get('application_protocol_instructions', ''))
    if size <= TASK_INPUT_CHARACTER_BUDGET:
        return payload
    ranked = (context.get('api_flow') or {}).get('history_source_priority') or [
        e['source_run_id'] for e in reversed(history) if e.get('source_run_id')]
    keep = {payload.get('reply_to_run_id'), ranked[0] if ranked else None}
    by_id = {e['source_run_id']: e for e in history if e.get('source_run_id')}
    dropped = set()
    for run_id in reversed(ranked):
        if size <= TASK_INPUT_CHARACTER_BUDGET:
            break
        if run_id in by_id and run_id not in keep:
            size -= len(json.dumps(by_id[run_id], ensure_ascii=False, separators=(',', ':'))) + 1
            dropped.add(run_id)
    payload['history'] = [entry for entry in history if entry.get('source_run_id') not in dropped]
    return payload
