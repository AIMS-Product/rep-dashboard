import unittest

from rep_conversion import QUALIFIED_LEAD_FIELD, attach_conversion


class RepConversionTests(unittest.TestCase):
    def test_close_source_counts_use_the_total_show_rate_cohort(self):
        active = {'name': 'Active', 'rep_owner_id': 'rep-id',
                  'shown': 1, 'no_shows': 1, 'qualified_shown': 0, 'deals': 1}
        view = dict(reps=[active], historical_closers=dict(shown=0, no_shows=0, qualified_shown=0, deals=0),
                    total_shown=1, total_no_shows=1, total_qualified_shown=0, total_deals=1)
        scope = {
            'qualified_win_basis': QUALIFIED_LEAD_FIELD,
            'user_map': {'rep-id': 'Active', 'old-id': 'Historical'},
            'occurred_rows': [{'owner': 'Active', 'lead_id': 'first'}, {'owner': 'Active', 'lead_id': 'second'}],
            'canceled_first_calls': [{'owner': 'rep-id', 'lead_id': 'canceled'},
                                     {'owner': 'old-id', 'lead_id': 'historical'}],
            'opportunities': [{'user_id': 'rep-id', 'lead_id': 'earlier-period-win', 'lead_qualified': False}],
        }
        sources = {'first': 'Webinar', 'second': 'Webinar', 'canceled': 'Webinar',
                   'historical': '', 'earlier-period-win': 'Referral'}
        week = {**view}
        attach_conversion({**view, 'weeks': {'week': week}},
                          {**scope, 'weeks': {'week': scope}, 'close_rate_sources': sources})
        result = week['scorecard_conversion']
        self.assertEqual(result['reps']['rep-id']['close_rate_by_source'], [
            {'source': 'Webinar', 'booked': 3, 'wins': 0, 'rate': 0.0},
            {'source': 'Referral', 'booked': 0, 'wins': 1, 'rate': None},
        ])
        self.assertEqual(result['historical']['close_rate_by_source'], [
            {'source': 'Unattributed', 'booked': 1, 'wins': 0, 'rate': 0.0},
        ])
        self.assertEqual(sum(row['booked'] for row in result['team']['close_rate_by_source']), 4)

    def test_qualified_wins_require_same_lead_and_closer_and_a_call_by_win_date(self):
        def result(shown, no_shows, qualified, deals):
            return dict(shown=shown, no_shows=no_shows, qualified_shown=qualified, deals=deals)

        rep = {'name': 'Active', 'rep_owner_id': 'owner-a', **result(3, 1, 2, 3)}
        view = dict(reps=[rep], historical_closers=result(1, 0, 1, 1),
                    total_shown=4, total_no_shows=1, total_qualified_shown=3, total_deals=4)
        scope = {
            'user_map': {'owner-a': 'Active', 'owner-b': 'Historical'},
            'canceled_first_calls': [{'owner': 'owner-a'}, {'owner': 'owner-b'}],
            'occurred_rows': [
                dict(appointment_closer='owner-a', lead_id='matched', qualified_show=True, starts_at='2026-12-02T06:00:00+00:00'),
                dict(appointment_closer='owner-a', lead_id='too-late', qualified_show=True, starts_at='2026-12-03T20:00:00+00:00'),
                dict(appointment_closer='owner-b', lead_id='wrong-owner', qualified_show=True, starts_at='2026-12-01T20:00:00+00:00'),
            ],
            'opportunities': [
                dict(user_id='owner-a', lead_id='matched', date_won='2026-12-01'),
                dict(user_id='owner-a', lead_id='too-late', date_won='2026-12-02'),
                dict(user_id='owner-a', lead_id='wrong-owner', date_won='2026-12-01'),
                dict(user_id='owner-b', lead_id='wrong-owner', date_won='2026-12-03'),
            ],
        }
        week = {**view}
        attach_conversion({**view, 'weeks': {'2026-11-27': week}}, {**scope, 'weeks': {'2026-11-27': scope}})
        output = week['scorecard_conversion']
        self.assertEqual(output['reps']['owner-a'], dict(shown=3, no_show=1, qualified=2, wins=3, canceled=1, qualified_wins=1))
        self.assertEqual(output['historical']['qualified_wins'], 1)
        self.assertEqual(output['team']['qualified_wins'], 2)
        self.assertEqual(output['team']['canceled'], 2)

    def test_qualified_lead_wins_count_without_a_matching_appointment(self):
        rep = {'name': 'Active', 'rep_owner_id': 'owner-a',
               'shown': 1, 'no_shows': 0, 'qualified_shown': 1, 'deals': 3}
        view = {
            'reps': [rep],
            'historical_closers': {'shown': 0, 'no_shows': 0, 'qualified_shown': 0, 'deals': 1},
            'total_shown': 1, 'total_no_shows': 0, 'total_qualified_shown': 1, 'total_deals': 4,
        }
        scope = {
            'qualified_win_basis': QUALIFIED_LEAD_FIELD,
            'user_map': {'owner-a': 'Active', 'owner-b': 'Historical'},
            'canceled_first_calls': [],
            'opportunities': [
                {'user_id': 'owner-a', 'lead_id': 'prior-period-call', 'lead_qualified': True},
                {'user_id': 'owner-a', 'lead_id': 'another-closers-call', 'lead_qualified': True},
                {'user_id': 'owner-a', 'lead_id': 'not-qualified', 'lead_qualified': False},
                {'user_id': 'owner-b', 'lead_id': 'outside-active-roster', 'lead_qualified': True},
            ],
        }
        week = {**view}
        attach_conversion(view, {**scope, 'weeks': {}})
        attach_conversion({**view, 'weeks': {'2026-11-27': week}}, {**scope, 'weeks': {'2026-11-27': scope}})
        for result in (view, week):
            conversion = result['scorecard_conversion']
            self.assertEqual(conversion['qualified_win_basis'], QUALIFIED_LEAD_FIELD)
            self.assertEqual(conversion['reps']['owner-a']['qualified_wins'], 2)
            self.assertEqual(conversion['reps']['owner-a']['qualified'], 1)
            self.assertEqual(conversion['historical']['qualified_wins'], 1)
            self.assertEqual(conversion['team']['qualified_wins'], 3)
            self.assertEqual(conversion['team']['wins'], 4)

    def test_legacy_replay_omits_conversion(self):
        view = {}
        attach_conversion(view, {})
        self.assertEqual(view, {})
