"""Project durable changes into the chat without depending on the model's answer."""

from sqlalchemy import select

from assistant_api.models import MatterChange


def _entries(receipt, changed=None):
    """Render confirmed entities only. Foreign keys on a reminder do not constitute other writes."""
    data = receipt.get('data')
    if (receipt.get('status') != 'succeeded' or receipt.get('http_status') == 202
            or receipt.get('effect') not in {'write', 'preview'} or not isinstance(data, dict)
            or data.get('applied') is False):
        return []
    receipt_id = receipt.get('receipt_id') or f"step-{receipt.get('step', 0)}"
    entries = []
    draft = data.get('draft') or (data if 'draft_id' in data else None)
    if isinstance(draft, dict) and draft.get('draft_id') and draft.get('status'):
        label = {'confirmed': '草稿已确认', 'cancelled': '草稿已取消'}.get(draft['status'], '草稿已保存')
        entries.append({'receipt_id': receipt_id, 'record_id': draft['draft_id'], 'label': label,
                        'title': (draft.get('payload') or {}).get('title') or '安排草稿'})
    if receipt['effect'] != 'write':
        return entries

    source = changed if changed is not None else data
    # Direct TodoRead and ReminderRead lack a wrapper. Pick the most specific primary key.
    direct_kind = next((kind for kind in ('reminder', 'todo', 'schedule')
                        if data.get(kind + '_id') and data.get('title')), None)
    for kind, plural, label, time_field in (
        ('schedule', 'schedules', '日程', 'starts_at'), ('todo', 'todos', '待办', 'due_at'),
        ('reminder', 'reminders', '提醒', 'trigger_at'),
    ):
        rows = list(source.get(plural) or [])
        if isinstance(source.get(kind), dict):
            rows.insert(0, source[kind])
        if kind == 'schedule' and changed is not None:
            rows.extend(changed.get('adjacent_schedules') or [])
            rows.extend(changed.get('cancelled_schedules') or [])
        if kind == direct_kind and changed is None:
            rows.append(data)
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or not row.get(kind + '_id') or not row.get('title'):
                continue
            record_id = row[kind + '_id']
            if record_id in seen:
                continue
            seen.add(record_id)
            action = {'cancelled': '已取消', 'done': '已完成', 'acknowledged': '已知晓'}.get(row.get('status'))
            if not action:
                action = '已更新' if receipt.get('operation_id') in {'update_todo', 'update_schedule'} else '已保存'
            entries.append({'receipt_id': receipt_id, 'record_id': record_id, 'label': label + action,
                            'title': row['title'], 'at': row.get(time_field)})
    return entries


async def saved_entries(db, user_id, receipt):
    """Prefer the account's committed change journal over a response listing associated records."""
    data = receipt.get('data')
    changed = None
    if receipt['effect'] == 'write' and isinstance(data, dict) and data.get('change_id'):
        changed = await db.scalar(select(MatterChange.after_json).where(
            MatterChange.user_id == user_id, MatterChange.change_id == data['change_id']))
    return _entries(receipt, changed)


def business_receipts(flow):
    """Return saved changes in execution order; project older receipts from their actual response."""
    return [entry for receipt in flow.get('receipts', []) for entry in
            (receipt['business_receipts'] if 'business_receipts' in receipt else _entries(receipt))]
