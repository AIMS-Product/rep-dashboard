from copy import deepcopy
from datetime import datetime, timezone
import unittest
from followup_metrics import attach_followup_metrics, prepare_followups, verify_followup_evidence
from test_followup_metrics import shared_example, first, meeting, REPS
from shared_close_meetings import SharedCloseMeetings
from shared_periods import week_start

class TrailingSecondCallTest(unittest.TestCase):
    def test_additional_scope_includes_showed_first_call_outside_report_period(self):
        canonical, meetings = shared_example()
        call = meeting('extra', 19, lead='extra', title='Vendingpreneurs Next Steps Call')
        row = first(call)
        canonical['second_call_scope'] = {'scheduled_rows': [row], 'occurred_rows': [row]}
        prepared = prepare_followups(canonical, SharedCloseMeetings([*meetings.rows, call]), {'reps': deepcopy(REPS)})
        self.assertIn('acti_extra', {episode['activity_id'] for episode in prepared[2]})

    def test_month_boundary_and_report_period_do_not_change_cohort(self):
        cutoff = datetime.fromisoformat('2026-12-01T10:00:00-08:00')
        owner = 'user_A'
        def episode(activity, start):
            at = datetime.fromisoformat(start).astimezone(timezone.utc)
            from datetime import timedelta
            return {'activity_id': activity, 'lead_id': 'lead_' + activity, 'lead_name': activity,
                    'starts_at': at, 'rep': owner, 'basis': 'assigned_closer',
                    'deadline': at + timedelta(days=14), 'second': None}
        prepared = (cutoff.astimezone(timezone.utc), {owner:'A'}, [
            episode('before', '2026-11-17T23:59:00-08:00'),
            episode('first', '2026-11-18T00:00:00-08:00'),
            episode('last', '2026-12-01T09:59:00-08:00'),
            episode('cutoff', '2026-12-01T10:00:00-08:00')], [])
        views = []
        for start, key in [('2026-12-01T00:00:00-08:00','month'), ('2026-11-24T00:00:00-08:00','week')]:
            board = {'reps':[{'name':'A','rep_owner_id':owner}]}
            details = attach_followup_metrics(board, prepared, datetime.fromisoformat(start), cutoff,
                period_key=key, week=week_start(cutoff.date()), trailing_second_call=True)
            verify_followup_evidence(board, {key: details})
            self.assertEqual([r['activity_id'] for r in details['team']['second_call']], ['first','last'])
            self.assertEqual((board['sales_followup']['second_start'],board['sales_followup']['second_end']), ('2026-11-18','2026-12-01'))
            views.append(board['sales_followup']['team']['second_call'])
        self.assertEqual(views[0], views[1])

if __name__ == '__main__': unittest.main()
