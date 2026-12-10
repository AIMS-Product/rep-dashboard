"""Read metadata for a fixed dashboard cohort and build a local scorecard preview."""
import argparse
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from adherence_rules import PACIFIC, parse_datetime, round_percent
from build_adherence_preview import (CloseClient, load_env_value, add_adherence_to_dashboard,
                                      LATEST_BOOKED_DATE_FIELD)
from scorecard_rules import CASH_FIELD, QUALIFIED_FIELD, SHOW_FIELD, post_call_exemption_reason, aggregate_post_call, cash_collected, post_call_result, owner_touch_result
from rep_roster import INACTIVE_CLOSERS
from rep_close_rate import THRESHOLDS
from scheduled_sms_evidence import collect_scheduling_receipts, event_time
from scorecard_details import attach_financial_details
from dashboard_qa import summarize_team_qa

PIPELINE_ID = 'pipe_78hyBUVS7IKikGEmstObu1'
WON_STATUS_ID = 'stat_WnFc0uhjcjV0cc3bVzdFVqDz7av6rbsOmOvHUsO6s03'


def apply_preview_roster(dashboard, *, process_extract=None):
    """Remove departed rows and their call/QA cohorts; preserve earned revenue."""
    retired = [rep for rep in dashboard['reps'] if rep['name'] in INACTIVE_CLOSERS]
    if not retired:
        return dashboard
    if process_extract is None:
        raise ValueError('A complete process extract is required to rebuild a changed roster')
    dashboard['reps'] = [rep for rep in dashboard['reps'] if rep['name'] not in INACTIVE_CLOSERS]
    for total, field in [('total_booked','booked'), ('total_shown','shown'),
                         ('total_qualified','qualified'), ('total_no_shows','no_shows'),
                         ('total_occurred_calls','occurred_calls'), ('total_scheduled_calls','scheduled_calls'),
                         ('total_unresolved_calls','unresolved_calls')]:
        dashboard[total] -= sum(rep.get(field, 0) for rep in retired)
    denominator = dashboard['total_occurred_calls']
    for target, numerator in [('team_show_rate', 'total_shown'),
                              ('team_qualification_rate', 'total_qualified'),
                              ('team_close_rate', 'total_deals')]:
        dashboard[target] = round(dashboard[numerator] / denominator * 100, 1) if denominator else None
    summarize_team_qa(dashboard)
    dashboard = add_adherence_to_dashboard(
        dashboard, extract=process_extract, preview_only=True,
        month_override=dashboard['adherence_meta']['period']['month'],
        candidate_booked_date_field=LATEST_BOOKED_DATE_FIELD,
        include_canceled_by_lead_status=True,
    )
    dashboard['adherence_meta']['preview_roster_exclusions'] = [rep['name'] for rep in retired]
    return dashboard


def cohort_for_rep(rep):
    cohorts = rep.get('adherence', {}).get('lead_cohorts', {})
    result = {}
    for key in ('follow_up_created', 'recap_email'):
        for bucket, leads in cohorts.get(key, {}).items():
            for lead in leads:
                identity = (lead['id'], lead.get('meeting_id') or lead.get('scored_call_at', ''))
                result.setdefault(identity, dict(lead, exempt=False))
                if bucket == 'exempt':
                    result[identity]['exempt'] = True
    return list(result.values())


def lead_exemption_metadata_at(client, lead_id, row, cutoff):
    """Restore Close exemption fields to the report cutoff when the lead changed later."""
    updated = event_time(row.get('date_updated'))
    if not updated:
        raise ValueError('Post-call lead metadata has no verified revision time')
    if updated <= cutoff:
        return row

    fields = {'status_id', f'custom.{QUALIFIED_FIELD}', f'custom.{SHOW_FIELD}'}
    params = {'lead_id': lead_id, 'object_type': 'lead', '_limit': 50,
              'date_updated__gte': cutoff.isoformat()}
    seen, newer = set(), []
    for _ in range(10):
        page = client.get('/event/', params)
        events = page.get('data')
        if not isinstance(events, list) or 'cursor_next' not in page:
            raise ValueError('Post-call exemption history was incomplete')
        for event in events:
            if event.get('object_type') != 'lead' or event.get('object_id') != lead_id:
                raise ValueError('Post-call exemption history escaped the requested lead')
            stamp = event_time(event.get('date_updated'))
            if not stamp:
                raise ValueError('Post-call exemption event has no verified time')
            if cutoff < stamp <= updated and event.get('action') == 'updated':
                newer.append((stamp, event['id'], event))
        cursor = page['cursor_next']
        if not cursor:
            break
        if not isinstance(cursor, str) or cursor in seen or not events:
            raise ValueError('Post-call exemption history pagination did not advance')
        seen.add(cursor)
        params['_cursor'] = cursor
    else:
        raise ValueError('Post-call exemption history exceeded the allowed source window')

    restored = dict(row)
    for _, _, event in sorted(newer, reverse=True):
        changed = fields.intersection(event.get('changed_fields') or ())
        if not changed:
            continue
        previous = event.get('previous_data')
        if not isinstance(previous, dict):
            raise ValueError('Post-call exemption update has no before-image')
        for name in changed:
            if name == 'status_id':
                if not previous.get('status_id'):
                    raise ValueError('Post-call exemption update lacks its previous lead status')
                restored['status_label'] = previous.get('status_label')
            restored[name] = (previous[name] if name in previous else
                              (previous.get('custom') or {}).get(name.removeprefix('custom.')))
    return restored


def collect(client, dashboard, *, as_of=None, opportunities=None, shared_meetings=None):
    started = as_of or datetime.now(PACIFIC)
    by_rep = {rep['rep_owner_id']: cohort_for_rep(rep) for rep in dashboard['reps']}
    ids = sorted({lead['id'] for leads in by_rep.values() for lead in leads})
    lead_metadata = {}
    for lead_id in ids:
        row = client.get('/lead/' + lead_id + '/', {'_fields':
            f'id,date_updated,status_id,status_label,opportunities,custom.{QUALIFIED_FIELD},custom.{SHOW_FIELD}'})
        if row.get('id') != lead_id:
            raise ValueError('Lead metadata read escaped requested scope')
        lead_metadata[lead_id] = lead_exemption_metadata_at(client, lead_id, row, started)
    activity = {}
    fields = {
        'emails': 'id,lead_id,user_id,status,direction,date_sent,date_created,activity_at',
        'sms': 'id,lead_id,user_id,status,direction,date_sent,date_created,activity_at,date_scheduled,date_updated',
        'meetings': 'id,lead_id,user_id,status,starts_at,ends_at,outcome_id,date_created,activity_at',
    }
    for kind, selected_fields in fields.items():
        if kind == "meetings" and shared_meetings is not None:
            activity[kind] = shared_meetings.for_leads(ids)
            continue
        grouped = defaultdict(list)
        endpoint = {'emails': 'email', 'sms': 'sms', 'meetings': 'meeting'}[kind]
        for offset in range(0, len(ids), 25):
            batch = ids[offset:offset + 25]
            for row in client.paginate(f'/activity/{endpoint}/',
                                      {'lead_id': ','.join(batch), '_fields': selected_fields}):
                if row.get('lead_id') not in batch:
                    raise ValueError('Activity read escaped requested lead scope')
                grouped[row['lead_id']].append(row)
        if kind == 'sms':
            for messages in grouped.values():
                collect_scheduling_receipts(client, messages, started)
        activity[kind] = dict(grouped)
        print(f'Collected {kind} metadata for post-call cohort', flush=True)
    tasks = {}
    for i, lead_id in enumerate(ids):
        tasks[lead_id] = list(client.paginate('/task/', {'lead_id': lead_id, 'view': 'all',
            '_fields': 'id,lead_id,_type,assigned_to,date,date_created,due_date,status'}))
        if (i + 1) % 25 == 0 or i + 1 == len(ids):
            print(f'Collected task metadata for {i + 1}/{len(ids)} leads', flush=True)
    month = dashboard['adherence_meta']['period']['month']
    opportunities = opportunities if opportunities is not None else list(client.paginate('/opportunity/', {
        'status_id': WON_STATUS_ID, 'date_won__gte': month + '-01',
        'date_won__lte': started.date().isoformat(),
        '_fields': f'id,lead_id,lead_name,user_id,pipeline_id,date_won,custom,custom.{CASH_FIELD}',
    }))
    ended = datetime.now(PACIFIC)
    return {'meta': {'started_at': started.isoformat(), 'ended_at': ended.isoformat(),
                     'as_of': started.isoformat(), 'api_requests': client.request_count},
            'cohorts': by_rep, 'activities': activity, 'tasks': tasks, 'lead_metadata': lead_metadata,
            'opportunities': [o for o in opportunities if o.get('pipeline_id') == PIPELINE_ID]}


def enrich(dashboard, capture):
    as_of = parse_datetime(capture['meta']['as_of'])
    activity = capture['activities']
    all_rows = []
    for rep in dashboard['reps']:
        rows = []
        for lead in capture['cohorts'].get(rep['rep_owner_id'], []):
            lead_id = lead['id']
            starts = parse_datetime(lead.get('scored_call_at'))
            matching = [m for m in activity['meetings'].get(lead_id, [])
                        if (m.get('id') == lead['meeting_id'] if lead.get('meeting_id') else
                            starts and parse_datetime(m.get('starts_at') or m.get('activity_at')) == starts)]
            if lead.get('meeting_id') and (len(matching) != 1 or
                    parse_datetime(matching[0].get('starts_at') or matching[0].get('activity_at')) != starts):
                raise ValueError('Accepted post-call meeting identity is missing, ambiguous or changed')
            if len(matching) > 1:
                matching.sort(key=lambda m: (str(m.get('status') or '').lower() in
                    {'canceled', 'declined-by-lead', 'declined-by-org'}, m.get('id', '')))
            meeting = matching[0] if matching else {}
            end = parse_datetime(meeting.get('ends_at'))
            if end and starts and end < starts:
                end = None
            metadata = capture.get('lead_metadata', {}).get(lead_id, lead)
            exclusion = post_call_exemption_reason(metadata, meeting)
            exempt = bool(exclusion) if lead_id in capture.get('lead_metadata', {}) else lead['exempt'] or bool(exclusion)
            evidence = post_call_result(call_end=end, call_start=starts, owner_id=rep['rep_owner_id'], now=as_of,
                exempt=exempt, emails=activity['emails'].get(lead_id, []),
                sms=activity['sms'].get(lead_id, []), tasks=capture['tasks'].get(lead_id, []),
                meetings=activity['meetings'].get(lead_id, []))
            evidence['exempt'] = exempt
            if exclusion:
                evidence['exemption_reason'] = exclusion
            rows.append(dict(lead, **evidence))
        rep['post_call_12h'] = aggregate_post_call(rows)
        adherence = rep.get('adherence')
        if adherence is not None:
            adherence['post_call_12h'] = rep['post_call_12h']
            adherence['post_call_pct'] = rep['post_call_12h']['pct']
            for key, label, flag in [('post_call_complete_12h', 'Email/SMS ≤12h AND next step', None),
                                     ('recap_12h', 'Recap sent ≤12h', 'recap_done'),
                                     ('next_step_12h', 'Task, meeting or scheduled SMS set ≤12h', 'next_step_done')]:
                due = [r for r in rows if r['state'] in {'completed', 'missed'}]
                done = sum(r[flag] if flag else r['state'] == 'completed' for r in due)
                adherence['steps'][key] = {'label': label, 'phase': 'post_call', 'done': done,
                    'eligible': len(due), 'pct': round_percent(done, len(due)),
                    **{state: rep['post_call_12h'][state] for state in ('pending', 'exempt', 'unknown')}}
                cohorts = {bucket: [] for bucket in ('completed', 'missed', 'pending', 'exempt', 'unknown')}
                for row in rows:
                    bucket = row['state']
                    if bucket in {'completed', 'missed'} and flag:
                        bucket = 'completed' if row[flag] else 'missed'
                    cohorts[bucket].append(row)
                adherence['lead_cohorts'][key] = cohorts
        if not rep.get("is_manager"):
            all_rows.extend(rows)
        rep_opps = [o for o in capture['opportunities'] if o.get('user_id') == rep['rep_owner_id']]
        amounts = [cash_collected(o) for o in rep_opps]
        rep['cash_collected'] = {
            'amount': round(sum(a for a in amounts if a is not None), 2) if any(a is not None for a in amounts) else None,
            'recorded': sum(a is not None for a in amounts), 'opportunities': len(amounts),
            'missing': sum(a is None for a in amounts),
        }
    dashboard['team_post_call_12h'] = aggregate_post_call(all_rows)
    cash = [r['cash_collected'] for r in dashboard['reps']]
    dashboard['team_cash_collected'] = {
        'amount': round(sum(c['amount'] or 0 for c in cash), 2) if any(c['recorded'] for c in cash) else None,
        **{key: sum(c[key] for c in cash) for key in ('recorded', 'opportunities', 'missing')},
    }
    dashboard['scorecard_meta'] = {
        **capture['meta'], 'preview_only': True, 'post_call_hours': 12,
        'post_call_scoring': 'category_average',
        'anchor': 'Actions count from meeting starts_at; deadline is 12 elapsed hours after ends_at (scheduled end)',
        'recap_basis': 'Any sent outbound email or SMS on the lead within 12 hours; no content/template/sender restriction',
        'next_step_basis': 'Task or meeting created, or outbound SMS verifiably scheduled, within the same 12-hour response window',
        'cohort_basis': 'Lost, Disqualified, Qualified = No and no-show calls excluded, plus existing exemptions; full active-roster process cohort; any-sender pre-call Loom links; VP/blank business-line process scope',
        'cash_basis': 'Cash Collected field on Sales Pipeline opportunities won this month, displayed owners only; not receipt-date reporting',
        'close_basis': 'Reuse existing rep dashboard close_rate and team_close_rate: closed / (shown + no-show), with its existing first-call eligibility and repeat-call rules',
        'targets': {'pre_call': 90, 'show_rate': 75, 'post_call_12h': 95,
                    'hot_followup': 95, 'warm_followup': 90, 'close_rate': THRESHOLDS['target'],
                    'cash_collected': 90000, 'qa': 80},
    }
    return attach_financial_details(dashboard, capture['opportunities'])


def add_followup_snapshot(dashboard, capture):
    """Use verified current owners/statuses; never relabel failed reads compliant."""
    definitions = [('hot_followup_72h', 72, {'stat_kY1aMGKOui3jjlgniY2LQWMadXN78cr7vTHVMPDCliy'}),
                   ('warm_followup_5d', 120, {'stat_fOwpEPCfmjC2LhrJEZE5T1btfKJRcgkMinycBxLPwS5'}),
                   ('general_followup_5d', 120, {'stat_mRxbAkfEqzEcmEF2Z5CkucMQocXAbwzs0hSlD0SzHEh'})]
    as_of = parse_datetime(capture['meta']['started_at'])
    errors = [row for row in capture['results'] if row.get('error')]
    if errors:
        raise ValueError(f'Follow-up capture has {len(errors)} unverified leads')
    for key, hours, statuses in definitions:
        groups = []
        for rep in dashboard['reps']:
            rows = []
            for item in capture['results']:
                lead = item['lead']
                if (lead.get('owner_id') != rep['rep_owner_id'] or lead.get('status_id') not in statuses
                        or lead.get('business_line') not in {'', 'Vendingpreneurs (VP)'}):
                    continue
                rows.append(dict(lead, url=f"https://app.close.com/lead/{lead['id']}/",
                                 **owner_touch_result(lead, item['activities'], as_of, hours)))
            rows.sort(key=lambda row: (row['last_owner_touch_at'] or '', row.get('name') or ''))
            eligible = len(rows)
            overdue = sum(row['state'] == 'overdue' for row in rows)
            groups.append({'id': rep['rep_owner_id'], 'name': rep['name'],
                           'eligible': eligible, 'overdue': overdue, 'done': eligible - overdue,
                           'pct': round_percent(eligible - overdue, eligible), 'leads': rows})
        total = sum(group['eligible'] for group in groups)
        done = sum(group['done'] for group in groups)
        dashboard[key] = {'hours': hours, 'as_of': as_of.isoformat(),
                          'collected_through': capture['meta']['ended_at'], 'groups': groups,
                          'eligible': total, 'done': done, 'overdue': total - done,
                          'pct': round_percent(done, total), 'target': 95 if hours == 72 else 90,
                          'scope': 'Current lead statuses; displayed lead owners; VP/blank business line; all booking dates'}
    dashboard['scorecard_meta']['followup_as_of'] = as_of.isoformat()
    return dashboard


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--capture', type=Path, required=True)
    parser.add_argument('--env-file', type=Path, required=True)
    parser.add_argument('--followup-capture', type=Path)
    parser.add_argument('--process-extract', type=Path)
    args = parser.parse_args()
    dashboard = apply_preview_roster(json.loads(args.baseline.read_text()),
        process_extract=json.loads(args.process_extract.read_text()) if args.process_extract else None)
    if args.capture.exists():
        capture = json.loads(args.capture.read_text())
    else:
        client = CloseClient(load_env_value([args.env_file], 'CLOSE_API_KEY'))
        capture = collect(client, dashboard)
        args.capture.parent.mkdir(parents=True, exist_ok=True)
        args.capture.write_text(json.dumps(capture))
        args.capture.chmod(0o600)
    result = enrich(dashboard, capture)
    if args.followup_capture:
        result = add_followup_snapshot(result, json.loads(args.followup_capture.read_text()))
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({k: result['team_post_call_12h'][k] for k in ('done', 'eligible', 'pending', 'exempt', 'unknown')}))


if __name__ == '__main__':
    main()
