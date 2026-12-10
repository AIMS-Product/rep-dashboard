"""Project four rates from the same first calls and wins as the joint report."""

from collections import Counter, defaultdict
from datetime import datetime
from itertools import chain
from zoneinfo import ZoneInfo

from rep_close_rate import summarize_source_counts

PACIFIC = ZoneInfo('America/Los_Angeles')
QUALIFIED_LEAD_FIELD = 'close_qualified_opp'
CLOSE_RATE_SOURCE_ROWS = ('occurred_rows', 'canceled_first_calls', 'opportunities')


def attach_conversion(rep, canonical):
    for view, scope in [(rep, canonical), *((rep['weeks'][key], period) for key, period in canonical.get('weeks', {}).items())]:
        if 'canceled_first_calls' not in scope:
            continue
        conversion = conversion_counts(view, scope)
        sources = canonical.get('close_rate_sources')
        if sources is not None:
            attach_close_rate_sources(view, scope, conversion, sources)
        view['scorecard_conversion'] = conversion


def attach_close_rate_sources(view, scope, conversion, sources):
    users = scope['user_map']
    active = {rep['name']: rep['rep_owner_id'] for rep in view['reps']}
    bookings, wins = defaultdict(list), defaultdict(list)

    def count(groups, name, lead_id):
        source = sources[lead_id]
        groups['team'].append(source)
        groups[active.get(name, 'historical')].append(source)

    for row in scope['occurred_rows']:
        count(bookings, row['owner'], row['lead_id'])
    for row in scope['canceled_first_calls']:
        count(bookings, users[row['owner']], row['lead_id'])
    for row in scope['opportunities']:
        count(wins, users.get(row['user_id'], 'Other / Non-Closer'), row['lead_id'])

    for key, group in chain(conversion['reps'].items(), ((name, conversion[name]) for name in ('historical', 'team'))):
        booked = group['shown'] + group['no_show'] + group['canceled']
        if (len(bookings[key]), len(wins[key])) != (booked, group['wins']):
            raise ValueError('First-call close rate by source differs from scorecard counts')
        group['close_rate_by_source'] = summarize_source_counts(bookings[key], wins[key])


def legacy_qualified_wins(scope):
    first_qualified_day = {}
    for row in scope['occurred_rows']:
        if row['qualified_show']:
            key = row['appointment_closer'], row['lead_id']
            day = datetime.fromisoformat(row['starts_at']).astimezone(PACIFIC).date().isoformat()
            first_qualified_day[key] = min(day, first_qualified_day.get(key, day))

    for opportunity in scope['opportunities']:
        first_day = first_qualified_day.get((opportunity['user_id'], opportunity['lead_id']))
        if first_day and first_day <= opportunity['date_won'][:10]:
            yield opportunity


def conversion_counts(view, scope):
    users = scope['user_map']
    canceled = Counter(users[row['owner']] for row in scope['canceled_first_calls'])
    by_lead_field = scope.get('qualified_win_basis') == QUALIFIED_LEAD_FIELD
    if by_lead_field:
        qualifying_opportunities = (row for row in scope['opportunities'] if row['lead_qualified'] is True)
    else:
        qualifying_opportunities = legacy_qualified_wins(scope)
    won = Counter(users.get(row['user_id'], 'Other / Non-Closer') for row in qualifying_opportunities)

    def counts(shown, no_show, qualified, wins, cancellations, qualified_wins):
        if qualified_wins > wins or qualified > shown:
            raise ValueError('Rep conversion counts do not reconcile')
        return {'shown': shown, 'no_show': no_show, 'canceled': cancellations,
                'qualified': qualified, 'wins': wins, 'qualified_wins': qualified_wins}

    active = {rep['name'] for rep in view['reps']}
    reps = {rep['rep_owner_id']: counts(rep['shown'], rep['no_shows'], rep['qualified_shown'], rep['deals'],
                                      canceled[rep['name']], won[rep['name']]) for rep in view['reps']}
    historical = view['historical_closers']
    historical = counts(historical['shown'], historical['no_shows'], historical['qualified_shown'], historical['deals'],
                        sum(canceled.values()) - sum(canceled[name] for name in active),
                        sum(won.values()) - sum(won[name] for name in active))
    team = counts(view['total_shown'], view['total_no_shows'], view['total_qualified_shown'], view['total_deals'],
                  sum(canceled.values()), sum(won.values()))
    if any(team[field] != historical[field] + sum(row[field] for row in reps.values()) for field in team):
        raise ValueError('Active Rep conversion counts and historical totals do not reconcile to the team')
    conversion = {'team': team, 'historical': historical, 'reps': reps}
    if by_lead_field:
        conversion['qualified_win_basis'] = QUALIFIED_LEAD_FIELD
    return conversion
