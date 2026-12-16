"""Current General book and verified period wins. All Close reads stay private."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from adherence_rules import PACIFIC, parse_datetime, round_percent
from build_adherence_preview import CloseClient
from collect_shared_followup import STATUSES

GENERAL = STATUSES[2]


def collect_general(key, followup, opportunities, meetings, canonical, cutoff):
    from mtd_v28.build import cancellation, preliminary_bucket
    active = {item['lead']['id'] for item in followup['results'] if item['lead']['status_id'] == GENERAL}
    won = {row['lead_id'] for row in opportunities}
    outcomes = canonical['close_meeting_outcomes']
    shown = {r['meeting_id'] for scope in (canonical, *canonical.get('weeks', {}).values())
             for r in scope['occurred_rows'] if r.get('occurred_kind') == 'show'}
    first = {}
    for lead_id, rows in meetings.for_leads(active | won).items():
        for row in rows:
            start = parse_datetime(row.get('starts_at'))
            label = outcomes.get(row.get('outcome_id'), '').strip().lower()
            if not start or start >= cutoff or cancellation(row, label):
                continue
            if row['id'] in shown or (label == 'completed' and preliminary_bucket(row)):
                first[lead_id] = min(first.get(lead_id, date.max), start.date())

    def read(lead_id):
        client = CloseClient(key)
        tasks, history = [], []
        if lead_id in active:
            for task in client.paginate('/task/', {'lead_id': lead_id, 'view': 'all', '_type__in': 'lead',
                    '_fields': 'id,lead_id,_type,is_complete,is_dateless,date,due_date'}):
                if task['lead_id'] != lead_id:
                    raise ValueError('General task escaped scope')
                tasks.append(task)
        if lead_id in won and lead_id in first:
            for row in client.paginate('/activity/status_change/lead/', {'lead_id': lead_id,
                    '_fields': 'lead_id,old_status_id,new_status_id,date_created'}):
                if row['lead_id'] != lead_id:
                    raise ValueError('General history escaped scope')
                stamp = parse_datetime(row['date_created'])
                if stamp and stamp <= cutoff and GENERAL in (row.get('old_status_id'), row.get('new_status_id')):
                    history.append(stamp.date())
        return lead_id, (tasks, history)

    with ThreadPoolExecutor(max_workers=3) as pool:
        return first, dict(pool.map(read, sorted(active | won)))


def review(tasks, first, cutoff, touched):
    dates = [parse_datetime(t.get('date') or t.get('due_date'), date_at_end_of_day=True) for t in tasks
             if t.get('is_complete') is False and not t.get('is_dateless') and t.get('_type') == 'lead']
    due = min(filter(None, dates), default=None)
    release = first + timedelta(days=60) if first else None
    reasons = []
    if not first:
        reasons.append('Verify discovery')
    if not due:
        reasons.append('Add dated task')
    elif due < cutoff:
        reasons.append('Task overdue')
    if not touched:
        reasons.append('No touch in 14 days')
    if release and cutoff.astimezone(PACIFIC).date() >= release:
        reasons.append('Mark Lost or release to Lane 2')
    return dict(first_held=first and first.isoformat(), release_date=release and release.isoformat(),
                task_due=due and due.isoformat(), reasons=reasons, state='overdue' if reasons else 'within_window')


def apply_general(block, evidence, opportunities, cutoff):
    first, records = evidence
    winners = {}
    for win in sorted(opportunities, key=lambda w: (w['date_won'], w['id'])):
        lead = win['lead_id']
        day = date.fromisoformat(win['date_won'])
        if lead in first and 0 <= (day - first[lead]).days <= 60:
            if any(first[lead] <= stamp <= day for stamp in records[lead][1]):
                winners.setdefault(lead, win['user_id'])
    for group in block['groups']:
        group['touched'] = group['done']
        group['won_60d'] = sum(owner == group['id'] for owner in winners.values())
        for lead in group['leads']:
            lead.update(review(records[lead['id']][0], first.get(lead['id']), cutoff, lead['state'] == 'within_window'))
        group['overdue'] = sum(lead['state'] == 'overdue' for lead in group['leads'])
        group['done'] = group['eligible'] - group['overdue']
        group['pct'] = round_percent(group['done'], group['eligible'])
    for key in ('touched', 'won_60d', 'overdue', 'done'):
        block[key] = sum(group[key] for group in block['groups'])
    block['pct'] = round_percent(block['done'], block['eligible'])
