import unittest

from build_adherence_preview import add_adherence_to_dashboard


class SharedRepRosterTests(unittest.TestCase):
    def test_process_projection_keeps_the_pinned_account_when_display_names_collide(self):
        dashboard = {'month_label':'December 2026', 'reps':[{'name':'Same Name', 'rep_owner_id':'pinned'}]}
        extract = {
            'meta': {'month':'2026-12', 'complete':True, 'started_at':'2026-12-01T00:00:00-08:00',
                     'ended_at':'2026-12-01T00:00:00-08:00', 'api_requests':0},
            'users': {'pinned':'Same Name', 'different':'Same Name'},
            'leads': [], 'activities': {}, 'tasks': {},
        }
        result = add_adherence_to_dashboard(dashboard, extract=extract, accepted_process_rows=[])
        self.assertEqual(result['reps'][0]['rep_owner_id'], 'pinned')

    def test_nameless_close_account_uses_only_the_same_verified_pinned_identity(self):
        def project(users, names):
            dashboard = {'month_label':'December 2026', 'reps':[{'name':'New Closer', 'rep_owner_id':'pinned'}]}
            extract = {
                'meta': {'month':'2026-12', 'complete':True, 'started_at':'2026-12-01T00:00:00-08:00',
                         'ended_at':'2026-12-01T00:00:00-08:00', 'api_requests':0},
                'users': users, 'leads': [], 'activities': {}, 'tasks': {},
            }
            return add_adherence_to_dashboard(dashboard, extract=extract, accepted_process_rows=[],
                                              verified_rep_names=names)

        users = {'pinned':'', 'historic':'New Closer'}
        result = project(users, {'pinned':'New Closer'})
        self.assertEqual(result['reps'][0]['rep_owner_id'], 'pinned')
        self.assertEqual(users['pinned'], '')
        for raw, pinned in [({}, {'pinned':'New Closer'}),
                            ({'pinned':'Different Name'}, {'pinned':'New Closer'}),
                            ({'pinned':''}, {'other':'New Closer'})]:
            with self.subTest(raw=raw, pinned=pinned), self.assertRaisesRegex(ValueError, 'identity disagrees'):
                project(raw, pinned)
