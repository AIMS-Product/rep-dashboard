from datetime import datetime
from email.message import Message
from io import BytesIO
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

from avoma_scores import SCORECARD_TEMPLATE, avoma_step_catalog, fetch_avoma_evaluations, read_avoma_json
from dashboard_qa import apply_period_avoma_qa, capture_avoma_qa
from rep_scorecard_qa import linked_meetings

START = datetime.fromisoformat('2026-12-01T00:00:00-08:00')
WEEK = datetime.fromisoformat('2026-12-04T00:00:00-08:00')
END = datetime.fromisoformat('2026-12-04T12:00:00-08:00')
PRIMARY = 'ariella@vendingpreneurshq.com'
ALIAS = 'ariella@modern-amenities.com'
OTHER = 'rep@example.com'


def step(identity, order, score):
    return {'question_uuid': identity, 'question_text': identity.title(), 'order': order,
            'score': score, 'justification': 'private feedback', 'answer_text': 'private response'}


def evaluation(meeting, email, score, questions, *, day='02', modified='03'):
    return {
        'uuid': f'{meeting}-{email}', 'scorecard_template_name': SCORECARD_TEMPLATE,
        'modified': f'2026-12-{modified}T10:00:00-08:00',
        'meeting': {'uuid': meeting, 'start_at': f'2026-12-{day}T09:00:00-08:00'},
        'scored_for': {'email': email}, 'overall_score': score, 'evaluations': questions,
    }


class RepQaStepsTest(unittest.TestCase):
    def setUp(self):
        self.rows = [evaluation('same-call', PRIMARY, 5, [step('opening', 0, 5)]),
                     evaluation('same-call', ALIAS, 2, [step('opening', 0, 1)], modified='04'),
                     evaluation('older-account-call', ALIAS, 4, [step('opening', 0, 5),
                                                                step('discovery', 1, None)]),
                     evaluation('distinct-current-call', PRIMARY, 3, [step('opening', 0, 3),
                                                                       step('discovery', 1, 0)],
                                day='04', modified='04'),
                     evaluation('different-rep', OTHER, 2, [step('opening', 0, None),
                                                            step('discovery', 1, 5)])]
        self.excluded = evaluation('not-qualified', PRIMARY, 5, [step('excluded-only-step', 2, 5)])
        self.emails = {'owner1': '  ARIELLA@vendingpreneurshq.com ', 'owner2': OTHER, 'owner3': 'none@example.com'}
        self.dashboard = {'reps': [{'rep_owner_id': owner} for owner in self.emails]}

    def test_counts_distinct_calls_across_aliases_and_uses_latest_scored_revision(self):
        evaluations = [*self.rows, self.excluded]
        capture = (self.rows, evaluations, self.emails, avoma_step_catalog(evaluations))
        result = apply_period_avoma_qa(self.dashboard, capture, START, END, END)
        rep, other, missing = result['reps']
        self.assertEqual((rep['qa_score'], rep['qa_score_count']), (3.0, 3))
        self.assertEqual(rep['qa_steps'], {'opening': {'score': 3.0, 'count': 3},
                                           'discovery': {'score': 0.0, 'count': 1}})
        self.assertEqual(other['qa_steps'], {'discovery': {'score': 5.0, 'count': 1}})
        self.assertEqual(missing['qa_steps'], {})
        self.assertIsNone(missing['qa_score'])
        self.assertEqual(result['team_qa_score_count'], 4)
        self.assertEqual(result['team_qa_steps']['discovery'], {'score': 2.5, 'count': 2})
        self.assertEqual([row['id'] for row in result['qa_score_meta']['steps']],
                         ['opening', 'discovery', 'excluded-only-step'])
        self.assertNotIn('excluded-only-step', result['team_qa_steps'])
        self.assertEqual(rep['qa_all']['count'], 4)
        self.assertEqual(result['team_qa_all']['count'], 5)
        self.assertEqual(result['team_qa_all']['steps']['excluded-only-step'], {'score': 5.0, 'count': 1})
        self.assertNotIn('private feedback', repr(result))
        self.assertNotIn('private response', repr(result))
        self.assertNotIn('same-call', repr(result))

    def test_week_uses_call_time_and_keeps_the_full_rubric(self):
        capture = (self.rows, self.rows, self.emails, avoma_step_catalog(self.rows))
        result = apply_period_avoma_qa(self.dashboard, capture, WEEK, END, END)
        self.assertEqual(result['team_qa_score_count'], 1)
        self.assertEqual(result['team_qa_steps']['opening'], {'score': 3.0, 'count': 1})
        self.assertEqual(len(result['qa_score_meta']['steps']), 2)

    def test_capture_keeps_rubric_metadata_from_calls_outside_the_qualified_cohort(self):
        package = ([self.rows[0]], [self.rows[0], self.excluded])
        with patch('dashboard_qa.fetch_qualified_evaluations', return_value=package), \
                patch('dashboard_qa.close_user_emails', return_value=self.emails):
            qualified, all_scored, emails, steps = capture_avoma_qa(START, END, None)
        self.assertEqual(qualified, [self.rows[0]])
        self.assertEqual(all_scored, [self.rows[0], self.excluded])
        self.assertEqual(emails, self.emails)
        self.assertEqual([row['id'] for row in steps], ['opening', 'excluded-only-step'])

    def test_outcome_lookup_scopes_the_listing_and_uses_exact_fallback(self):
        outside = evaluation('outside-range', PRIMARY, 4, [], day='01')
        with patch('avoma_scores.fetch_avoma_evaluations', return_value=[{'uuid': 'distinct-current-call'}]) as listing, \
                patch('avoma_scores.fetch_avoma_meeting', return_value={'uuid': 'exact-fallback'}) as fetch:
            fallback = evaluation('exact-fallback', ALIAS, 4, [], day='04')
            rows = linked_meetings([outside, self.rows[3], fallback], 'token', WEEK, END)
        self.assertEqual(rows, [{'uuid': 'distinct-current-call'}, {'uuid': 'exact-fallback'}])
        listing.assert_called_once_with('token', WEEK, END, resource='meetings',
                                        attendee_emails=[ALIAS, PRIMARY],
                                        stop_after_ids={'distinct-current-call', 'exact-fallback'})
        fetch.assert_called_once_with('token', 'exact-fallback')

    def test_meeting_listing_stops_when_every_linked_meeting_is_found(self):
        payload = {'results': [{'uuid': 'one'}], 'next': 'https://api.avoma.com/v1/meetings/?page=2'}
        with patch('avoma_scores.read_avoma_json', return_value=payload) as fetch:
            rows = fetch_avoma_evaluations('token', START, END, resource='meetings',
                                           attendee_emails=[OTHER], stop_after_ids={'one'})
        self.assertEqual(rows, payload['results'])
        fetch.assert_called_once()
        self.assertIn('attendee_emails=rep%40example.com', fetch.call_args.args[0].full_url)

    def test_rate_limited_meeting_reads_honor_retry_after_and_back_off(self):
        request = Request('https://api.avoma.com/v1/meetings/')
        headers = Message()
        headers['Retry-After'] = '90'
        payload = {'results': []}
        with patch('avoma_scores.urlopen', side_effect=[HTTPError(request.full_url, 429, 'rate limit', headers, None),
                                                        HTTPError(request.full_url, 429, 'rate limit', Message(), None),
                                                        BytesIO(json.dumps(payload).encode())]), \
                patch('avoma_scores.sleep') as wait:
            self.assertEqual(read_avoma_json(request, 'meetings'), payload)
        self.assertEqual([call.args[0] for call in wait.call_args_list], [90, 30])

    def test_missing_provider_data_stays_unavailable(self):
        result = apply_period_avoma_qa(self.dashboard, (None, None, {}, []), START, END, END)
        self.assertFalse(result['qa_score_meta']['available'])
        self.assertIsNone(result['team_qa_score'])
        self.assertEqual(result['team_qa_steps'], {})


if __name__ == '__main__':
    unittest.main()
