from copy import deepcopy
import unittest
from followup_metrics import prepare_followups, attach_followup_metrics, verify_followup_evidence
from shared_close_meetings import SharedCloseMeetings
from shared_periods import week_start
from test_followup_metrics import REPS, shared_example, meeting, first, CUTOFF
from datetime import datetime

class TerminalSecondCallTest(unittest.TestCase):
    def test_closed_unbooked_excluded_but_booked_and_slots_stay(self):
        canonical, meetings = shared_example()
        originals = deepcopy(canonical)
        extras=[]
        for name,label in [('won','🏆 Closed / Won'),('lost','💔 Lost'),('dq','Disqualified'),('dq_short','DQ'),('closed','Closed'),('warm','WARM - Follow up')]:
            call=meeting('terminal_'+name, 21, lead='terminal_'+name, title='Vendingpreneurs Next Steps Call')
            row=first(call); row['lead_status_label']=label
            canonical['scheduled_rows'].append(row); canonical['occurred_rows'].append(row);extras.append(call)
        # A booked lead that later closes lost keeps its credit; closed won is removed.
        for rows in (canonical['scheduled_rows'], canonical['occurred_rows']):
            next(row for row in rows if row['meeting_id']=='acti_firstC')['lead_status_label']='💔 Lost'
            next(row for row in rows if row['meeting_id']=='acti_firstA')['lead_status_label']='🏆 Closed / Won'
        board={'reps':deepcopy(REPS)}
        prepared=prepare_followups(canonical,SharedCloseMeetings([*meetings.rows,*extras]),board)
        episodes={row['activity_id']:row for row in prepared[2]}
        for name in ('won','lost','dq','dq_short','closed'):
            self.assertNotIn('acti_terminal_'+name,episodes)
        self.assertIn('acti_terminal_warm',episodes)
        self.assertIsNotNone(episodes['acti_firstC']['second'])
        self.assertNotIn('acti_firstA',episodes)
        original=prepare_followups(originals,meetings,board)
        self.assertEqual(prepared[3],original[3])
        cutoff=datetime.fromisoformat(CUTOFF)
        details=attach_followup_metrics(board,prepared,datetime.fromisoformat('2026-11-01T00:00:00-07:00'),cutoff,period_key='month',week=week_start(cutoff.date()),trailing_second_call=True)
        verify_followup_evidence(board,{'month':details})
        self.assertTrue(all(row['activity_id'] not in {'acti_terminal_won','acti_terminal_lost','acti_terminal_dq','acti_terminal_closed'} for row in details['team']['second_call']))

    def test_only_qualified_shown_first_calls_count(self):
        canonical, meetings = shared_example()
        board={'reps':deepcopy(REPS)}
        baseline={row['activity_id'] for row in prepare_followups(deepcopy(canonical),meetings,board)[2]}
        self.assertIn('acti_firstA',baseline)
        for rows in (canonical['scheduled_rows'], canonical['occurred_rows']):
            next(row for row in rows if row['meeting_id']=='acti_firstA')['qualified_show']=False
        prepared=prepare_followups(canonical,meetings,board)
        self.assertEqual({row['activity_id'] for row in prepared[2]}, baseline-{'acti_firstA'})

    def test_won_status_id_excluded(self):
        from adherence_rules import WON_STATUS_ID
        canonical, meetings = shared_example()
        for rows in (canonical['scheduled_rows'], canonical['occurred_rows']):
            next(row for row in rows if row['meeting_id']=='acti_firstB')['lead_status_id']=WON_STATUS_ID
        prepared=prepare_followups(canonical,meetings,{'reps':deepcopy(REPS)})
        self.assertNotIn('acti_firstB',{row['activity_id'] for row in prepared[2]})

if __name__=='__main__': unittest.main()
