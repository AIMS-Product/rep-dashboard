"""Reconcile the Booked, Shown, and Qualified drawers with the accepted counts."""

import re

METRICS = ('booked', 'shown', 'qualified')
CLOSE_LEAD_ID = re.compile(r'lead_[A-Za-z0-9]+')
PUBLIC_LEAD_FIELDS = ('lead_name', 'rep', 'rep_id', 'day', 'shown', 'qualified')


def attach_first_call_details(rep, canonical, evidence):
    scopes = [('month', rep, canonical)]
    scopes.extend((key, rep['weeks'][key], scope) for key, scope in canonical.get('weeks', {}).items())
    for key, view, scope in scopes:
        owners = {row['name']: row['rep_owner_id'] for row in view['reps']}
        period = evidence[key]
        calls = []
        for row in sorted(scope['occurred_rows'], key=lambda row: (row['starts_at'], row['meeting_id'])):
            calls.append({
                'lead_name': row['lead_name'] or 'Close lead',
                'lead_id': row['lead_id'],
                'rep': row['owner'],
                'rep_id': owners.get(row['owner']),
                'starts_at': row['starts_at'],
                'day': row['scheduled_date_pt'],
                'shown': row['occurred_kind'] == 'show',
                'qualified': bool(row['qualified_contribution']),
            })
        for owner, details in period.items():
            details['first_calls'] = calls if owner == 'team' else [row for row in calls if row['rep_id'] == owner]
        view['first_call_breakdown'] = first_call_breakdown(view, period)
        view['first_call_leads'] = public_first_call_leads(calls)


def public_first_call_leads(calls):
    """Use only the lead display and attribution fields needed for the public drawer."""
    return [
        {**{key: row[key] for key in PUBLIC_LEAD_FIELDS},
         'lead_id': row['lead_id'] if CLOSE_LEAD_ID.fullmatch(row['lead_id'] or '') else None}
        for row in calls
    ]


def first_call_breakdown(view, period):
    team = period['team']['first_calls']
    scopes = [('team', team, {metric: view[f'total_{metric}'] for metric in METRICS}),
              ('historical', [row for row in team if row['rep_id'] is None], view['historical_closers'])]
    for rep in view['reps']:
        owner = rep['rep_owner_id']
        calls = [row for row in team if row['rep_id'] == owner]
        if period.get(owner, {}).get('first_calls', []) != calls:
            raise ValueError('Rep first-call details differ from the corresponding team rows')
        scopes.append((owner, calls, rep))

    result = {}
    for owner, calls, counts in scopes:
        days = {}
        for row in calls:
            day = days.setdefault(row['day'], dict.fromkeys(METRICS, 0))
            day['booked'] += 1
            day['shown'] += int(row['shown'])
            day['qualified'] += int(row['qualified'])
        if any(sum(day[metric] for day in days.values()) != counts[metric] for metric in METRICS):
            raise ValueError(f'First-call drilldown counts differ from the scorecard for {owner}')
        result[owner] = days
    return result


def verify_first_call_details(rep, evidence):
    for view in (rep, *rep.get('weeks', {}).values()):
        if 'first_call_breakdown' not in view:
            continue
        period = evidence[view['sales_followup']['period']]
        if view['first_call_breakdown'] != first_call_breakdown(view, period):
            raise ValueError('Published first-call breakdown differs from appointment evidence')
        if ('first_call_leads' in view
                and view['first_call_leads'] != public_first_call_leads(period['team']['first_calls'])):
            raise ValueError('Published first-call leads differ from appointment evidence')
