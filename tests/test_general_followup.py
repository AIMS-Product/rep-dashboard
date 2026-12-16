import sys
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from general_followup import apply_general, collect_general, review, GENERAL
from shared_close_meetings import SharedCloseMeetings

NOW = datetime.fromisoformat('2026-12-15T12:00:00-08:00')
DUE = dict(_type='lead', date='2026-12-15', is_complete=False, lead_id='open')


class GeneralTests(unittest.TestCase):
    def test_open_task(self):
        first = date(2026, 11, 1)
        self.assertEqual(review([DUE], first, NOW, True)['reasons'], [])
        self.assertEqual(review([dict(DUE, is_complete=True), dict(DUE, is_dateless=True)], None, NOW, True)['reasons'],
                         ['Verify discovery', 'Add dated task'])
        self.assertEqual(review([DUE, dict(DUE, date='2026-12-15T19:59:59Z')], first, NOW, False)['reasons'],
                         ['Task overdue', 'No touch in 14 days'])

    def test_general_census_separate_from_closed_lead_history(self):
        calls = [dict(id=day, starts_at=day+'T12:00:00Z', lead_id=lead, outcome_id='held')
                 for day, lead in [('2026-11-01', 'open'), ('2026-10-16', 'open'), ('2026-10-16', 'won')]]
        canonical = {'close_meeting_outcomes': {'held':'Completed'},
                     'occurred_rows':[dict(meeting_id=row['id'], occurred_kind='show') for row in calls]}
        followup = {'results':[{'lead':{'id':'open','status_id':GENERAL}}]}
        win = dict(id='opp', lead_id='won', user_id='rep', date_won='2026-12-15')
        def pages(endpoint, params):
            if endpoint == '/task/':
                return [DUE]
            return [dict(lead_id='won', old_status_id=GENERAL, new_status_id='warm', date_created='2026-11-05')]
        with patch('general_followup.CloseClient') as client:
            client.return_value.paginate.side_effect = pages
            evidence = collect_general('fake', followup, [win], SharedCloseMeetings(calls), canonical, NOW)
        for wins, expected in [([win, win], 1), ([dict(win, date_won='2026-12-16')], 0), ([], 0)]:
            group = dict(id='rep', done=1, eligible=1, leads=[dict(id='open', state='within_window')])
            block = dict(groups=[group], eligible=1)
            apply_general(block, evidence, wins, NOW)
            self.assertEqual((block['touched'], block['overdue'], block['won_60d']), (1, 1, expected))
            self.assertEqual(group['leads'][0]['reasons'], ['Mark Lost or release to Lane 2'])
