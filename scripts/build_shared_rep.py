"""Enrich Rep and the Manager reporting windows from one Close and Avoma capture."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime, time
import json
from pathlib import Path

from build_adherence_preview import CloseClient, add_adherence_to_dashboard, load_env_value
from collect_scorecard_preview import add_followup_snapshot, cohort_for_rep, collect, enrich
from collect_shared_followup import collect_followup
from dashboard_qa import apply_period_avoma_qa, capture_avoma_qa
from followup_metrics import attach_followup_metrics, attach_untagged_meetings, prepare_followups, verify_followup_evidence
from untagged_meetings import untagged_meetings
from scorecard_rules import cash_collected
from shared_close_meetings import SharedCloseMeetings
from shared_periods import PACIFIC, week_start
from shared_sales_contract import derive_rep, make_rep_base, validate_pair

MANAGER_ADHERENCE = frozenset({"Joe Dysert"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--canonical', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--base', type=Path)
    parser.add_argument('--reuse-enrichment', action='store_true')
    parser.add_argument('--meeting-catalog', type=Path)
    args = parser.parse_args()

    canonical = json.loads(args.canonical.read_text())
    cutoff = datetime.fromisoformat(canonical['cutoff']).astimezone(PACIFIC)
    base = json.loads(args.base.read_text()) if args.base else make_rep_base(canonical)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.reuse_enrichment:
        if canonical.get('weeks'):
            raise ValueError('Weekly views require period-scoped evidence; cached MTD enrichment cannot supply it')
        rep = derive_rep(base, canonical)
    else:
        meetings = SharedCloseMeetings.read(args.meeting_catalog) if args.meeting_catalog else None
        key = load_env_value([], 'CLOSE_API_KEY')
        rep, weeks, followup_details = build_views(base, canonical, cutoff, meetings, key, args.output.parent)
        rep['weeks'] = weeks
        if followup_details:
            verify_followup_evidence(rep, followup_details)
            details_path = args.output.with_name('rep-followup.private.json')
            details_path.touch(mode=0o600, exist_ok=True)
            details_path.write_text(json.dumps(followup_details, sort_keys=True))
            details_path.chmod(0o600)
        checkpoint = args.output.with_name('weekly-reps.private.json')
        checkpoint.write_text(json.dumps(weeks))
        checkpoint.chmod(0o600)

    attach_month_summary(rep, canonical, cutoff)
    parity = validate_pair(rep, canonical['mtd'], canonical)
    args.output.write_text(json.dumps(rep, indent=2) + '\n')
    args.output.with_name('parity.json').write_text(json.dumps(parity) + '\n')
    print(json.dumps(parity))


def build_views(base, canonical, cutoff, meetings, close_key, private_dir):
    weeks = canonical.get('weeks', {})
    sources = (canonical, *weeks.values())
    def process_row(row):
        if 'original_process_closer' not in row:
            return row
        return {**row, 'appointment_closer': row['original_process_closer'], 'owner': row['original_process_owner']}

    process_rows = {row['meeting_id']: process_row(row) for scope in sources for row in scope['scheduled_rows']}
    opportunities = {row['id']: row for scope in sources for row in scope['opportunities']}


    month_start = cutoff.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    starts = [month_start, *(datetime.combine(date.fromisoformat(key), time.min, PACIFIC) for key in weeks)]
    with ThreadPoolExecutor(max_workers=1) as executor:
        qa_future = executor.submit(capture_avoma_qa, min(starts), cutoff, private_dir / 'avoma-evidence.private.json')
        month = cutoff.strftime('%Y-%m')
        extract_path = private_dir / 'precall-extract.private.json'
        union = add_adherence_to_dashboard(
            deepcopy(base), accepted_process_rows=list(process_rows.values()),
            shared_meetings=meetings, month_override=month, as_of=cutoff, audit_extract_path=extract_path,
            manager_adherence=MANAGER_ADHERENCE, verified_rep_names=canonical['user_map'],
        )
        extract = json.loads(extract_path.read_text())
        prepared_followups = prepare_followups(canonical, meetings, base)
        untagged = untagged_meetings(meetings.rows, prepared_followups[1], cutoff) if prepared_followups else []
        followup_details = {}
        post = collect(CloseClient(close_key), union, as_of=cutoff,
                       opportunities=list(opportunities.values()), shared_meetings=meetings)
        post_path = private_dir / 'post-capture.private.json'
        post_path.write_text(json.dumps(post))
        post_path.chmod(0o600)
        followup = collect_followup(close_key, union['reps'], cutoff)
        followup_path = private_dir / 'followup-evidence.private.json'
        followup_path.write_text(json.dumps(followup))
        followup_path.chmod(0o600)
        qa_capture = qa_future.result()

    def project(scope, start, end):
        dashboard = add_adherence_to_dashboard(
            deepcopy(base), extract=extract, month_override=month, as_of=cutoff,
            accepted_process_rows=[process_row(row) for row in scope['scheduled_rows']],
            manager_adherence=MANAGER_ADHERENCE, verified_rep_names=canonical['user_map'],
        )
        scoped_post = {**post,
                       'cohorts': {rep['rep_owner_id']: cohort_for_rep(rep) for rep in dashboard['reps']},
                       'opportunities': scope['opportunities']}
        dashboard = enrich(derive_rep(dashboard, scope), scoped_post)
        dashboard['scorecard_meta']['preview_only'] = False
        apply_period_avoma_qa(dashboard, qa_capture, start, end, cutoff)
        add_followup_snapshot(dashboard, followup)
        attach_cash_summary(dashboard, scope['opportunities'])
        period = scope.get('period')
        if period:
            dashboard['period'] = period
            dashboard['metric_definitions'].update(period_kind='week', period_start=period['start'])
        period_key = period['key'] if period else 'month'
        week = date.fromisoformat(period['start']) if period else week_start(cutoff.astimezone(PACIFIC).date())
        details = attach_followup_metrics(dashboard, prepared_followups, start, end,
                                          period_key=period_key, week=week, trailing_second_call=True)
        if details is not None:
            attach_untagged_meetings(dashboard, details, untagged, start, min(end, cutoff))
            followup_details[period_key] = details
        return dashboard

    monthly = project(canonical, month_start, cutoff)
    weekly = {key: project(scope, datetime.combine(date.fromisoformat(key), time.min, PACIFIC),
                           datetime.fromisoformat(scope['period']['end_exclusive']))
              for key, scope in weeks.items()}
    return monthly, weekly, followup_details


def attach_month_summary(rep, canonical, cutoff):
    today = [o for o in canonical['opportunities'] if o['date_won'][:10] == cutoff.date().isoformat()]
    grouped = defaultdict(list)
    for opportunity in today:
        name = canonical['user_map'].get(opportunity['user_id'], 'Historical closer')
        grouped[name].append(opportunity['reporting_revenue'])
    rep.update(today_deals=len(today), today_revenue=round(sum(o['reporting_revenue'] for o in today), 2),
               today_closers=[{'name': name, 'deals': len(values), 'total': round(sum(values), 2)}
                              for name, values in grouped.items()],
               day_of_month=cutoff.day, month_label=cutoff.strftime('%B %Y'))
    attach_cash_summary(rep, canonical['opportunities'])


def attach_cash_summary(rep, opportunities):
    amounts = []
    for row in rep['reps']:
        own = [opportunity for opportunity in opportunities if opportunity['user_id'] == row['rep_owner_id']]
        values = [cash_collected(opportunity) for opportunity in own]
        valid = [value for value in values if value is not None]
        row['cash_collected'] = {'amount': round(sum(valid), 2) if valid else None,
                                 'recorded': len(valid), 'missing': len(values) - len(valid),
                                 'opportunities': len(own)}
        amounts.extend(values)
        row.get('adherence', {}).pop('lead_results', None)
    valid = [value for value in amounts if value is not None]
    rep['team_cash_collected'] = {'amount': round(sum(valid), 2) if valid else None,
                                  'recorded': len(valid), 'missing': len(amounts) - len(valid),
                                  'opportunities': len(amounts)}


if __name__ == '__main__':
    main()
