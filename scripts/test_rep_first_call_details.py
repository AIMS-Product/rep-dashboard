import unittest

from rep_first_call_details import attach_first_call_details, verify_first_call_details


class FirstCallDetailsTests(unittest.TestCase):
    def test_counts_follow_accepted_outcomes_qualification_credit_and_period(self):
        def call(key, day, owner, shown, credit, lead_id):
            return {
                'meeting_id': key, 'scheduled_date_pt': day, 'starts_at': f'{day}T09:00:00-08:00',
                'owner': owner, 'occurred_kind': 'show' if shown else 'no_show',
                'qualified_contribution': credit, 'lead_name': 'Sample lead', 'lead_id': lead_id,
            }

        def view(period, active, historical):
            metrics = ('booked', 'shown', 'qualified')
            return {
                'sales_followup': {'period': period},
                'reps': [{'name': 'Active rep', 'rep_owner_id': 'user_active', **dict(zip(metrics, active))}],
                'historical_closers': dict(zip(metrics, historical)),
                **{f'total_{metric}': a + h for metric, a, h in zip(metrics, active, historical)},
            }

        first = call('1', '2026-12-03', 'Active rep', True, 1, 'lead_one')
        repeated = call('2', '2026-12-04', 'Active rep', False, 0, 'lead_one')
        historical = call('3', '2026-12-04', 'Former rep', False, 1, 'lead_two')
        week = '2026-12-04'
        report = view('month', (2, 1, 1), (1, 0, 1))
        report['weeks'] = {week: view(week, (1, 0, 1), (1, 0, 1))}
        canonical = {'occurred_rows': [repeated, first, historical], 'weeks': {
            week: {'occurred_rows': [dict(repeated, qualified_contribution=1), historical]},
        }}
        evidence = {period: {'team': {}, 'user_active': {}} for period in ('month', week)}
        attach_first_call_details(report, canonical, evidence)
        verify_first_call_details(report, evidence)
        detail = report['first_call_breakdown']
        self.assertEqual(detail['team'][week], {'booked': 2, 'shown': 0, 'qualified': 1})
        self.assertEqual(detail['historical'][week], {'booked': 1, 'shown': 0, 'qualified': 1})
        self.assertEqual(report['weeks'][week]['first_call_breakdown']['user_active'][week]['qualified'], 1)
        self.assertEqual([row['lead_id'] for row in evidence['month']['user_active']['first_calls']],
                         ['lead_one', 'lead_one'])
        self.assertNotIn('lead_one', str(detail))
        published = report['first_call_leads']
        self.assertEqual([row['lead_id'] for row in published], ['lead_one', 'lead_one', 'lead_two'])
        self.assertEqual(set(published[0]), {'lead_name', 'lead_id', 'rep', 'rep_id', 'day', 'shown', 'qualified'})
        self.assertTrue(published[0]['qualified'])
        self.assertFalse(published[1]['qualified'])
        self.assertEqual(len(report['weeks'][week]['first_call_leads']), 2)
        published[0]['lead_name'] = 'Wrong lead'
        with self.assertRaisesRegex(ValueError, 'Published first-call leads differ'):
            verify_first_call_details(report, evidence)
        published[0]['lead_name'] = 'Sample lead'

        detail['team'][week]['booked'] = 1
        with self.assertRaisesRegex(ValueError, 'differs from appointment evidence'):
            verify_first_call_details(report, evidence)

    def test_older_release_without_a_breakdown_still_verifies(self):
        verify_first_call_details({'reps': []}, {})
