"""Run the current MTD authority in its own process; private rows never publish."""
import os
import argparse,json,sys,tempfile,hashlib,re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime,time,timedelta
from shared_periods import PACIFIC, scheduled_between, week_metadata, week_starts, weekly_canonical
from shared_close_meetings import SharedCloseMeetings
from rep_conversion import CLOSE_RATE_SOURCE_ROWS, QUALIFIED_LEAD_FIELD
from attended_closer_credit import apply_attended_closer
from shared_sales_contract import dashboard_closer_roster
from urllib.error import HTTPError
from urllib.parse import urlsplit

RECEIVER_SNAPSHOT_PATH = '/internal/lane2/vp-booking-snapshot'


def past_week_reconciliation_pending(error, period):
    """Only the receiver's 409 for a closed past week may withhold that week's MTD page.

    Month-to-date and the current week stay strict: any other error is re-raised.
    """
    if not isinstance(error, HTTPError) or error.code != 409 or period.get('complete') is not True:
        return False
    if urlsplit(getattr(error, 'url', None) or error.filename or '').path != RECEIVER_SNAPSHOT_PATH:
        return False
    try:
        body = json.loads(error.read() or b'{}')
    except (ValueError, OSError):
        return False
    return isinstance(body, dict) and body.get('error') == 'snapshot_reconciliation_pending'


def collect_close_rate_sources(reader, canonical):
    from build import MAX_WORKERS, fetch_lead

    lead_ids = sorted({
        row['lead_id']
        for scope in (canonical, *canonical['weeks'].values())
        for dataset in CLOSE_RATE_SOURCE_ROWS
        for row in scope[dataset]
    })
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as workers:
        leads = workers.map(lambda lead_id: fetch_lead(reader, lead_id), lead_ids)
        return {lead_id: (lead.get('funnel') or '').strip() for lead_id, lead in zip(lead_ids, leads)}


def booking_witness(raw):
    rows = [{
        'activity_id': row['meeting_id'],
        'booked_day': row['booked_date_pt'],
        'bucket': row['bucket'],
        'appointment_closer': row['appointment_closer'],
        **({'booking_kind': 'live_transfer', 'setter': row['setter']}
           if row.get('booking_kind') == 'live_transfer' else {}),
    } for row in raw['rows'] if row['bucket'] in {'Lane 2', 'Social DMs'}]
    rows.sort(key=lambda row:(row['booked_day'],row['bucket'],row['activity_id']))
    if len({item['activity_id'] for item in rows}) != len(rows):
        raise ValueError('MTDv2 returned duplicated VP booking identities')
    counts = {bucket:sum(row['bucket']==bucket for row in rows) for bucket in ('Lane 2','Social DMs')}
    if (counts['Lane 2'],counts['Social DMs']) != (raw['totals']['lane2'],raw['totals']['social_dms']):
        raise ValueError('MTDv2 VP rollups differ from the independent Close bookings')
    return rows


def render_page(mtd,mtd_root,output):
    from publish_shadow import render_report
    navigation=json.loads((mtd_root/'v2/archives/nav.json').read_text())
    weeks = mtd.get('weeks', {})
    if weeks:
        active = {page['view']['key'] for page in weeks.values()}
        month = {**mtd['view'], 'live': True, 'href': 'mtd.html'}
        navigation['months'] = [
            ({**row, 'live': False, 'href': f"/mtd-funnel-dashboard/v2/archives/{row['key']}.html"}
             if row.get('live') else row)
            for row in navigation['months'] if row['key'] != month['key']
        ] + [month]
        navigation['months'].sort(key=lambda row: row['key'])
        navigation['weeks'] = sorted([
            *(row for row in navigation['weeks'] if row['key'] not in active),
            *({**page['view'], 'href': f'mtd-week-{key}.html'} for key, page in weeks.items()),
        ], key=lambda row: row['key'])
        for key, report in weeks.items():
            render_mtd_page(report, output.with_name(f'mtd-week-{key}.html'), navigation, render_report, live=True)
    render_mtd_page(mtd, output, navigation, render_report, live=bool(weeks))


def render_mtd_page(mtd, output, navigation, render_report, *, live):
    render_report(mtd, output, navigation)
    html = output.read_text()
    if live:
        # The frozen archive picker replaces selectors from an independent index.
        # The joint release already supplies exact same-cutoff choices.
        html = re.sub(r'<script src="/mtd-funnel-dashboard/v2/archives/picker\.js[^"]*"></script>', '', html)
    output.write_text(re.sub(r'''(["'])/mtd-funnel-dashboard/''',
                             r"\1https://aims-product.github.io/mtd-funnel-dashboard/", html))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mtd-root',type=Path,required=True);parser.add_argument('--roster',type=Path,required=True)
    parser.add_argument('--cutoff',required=True);parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--render-only',action='store_true')
    meetings = parser.add_mutually_exclusive_group()
    meetings.add_argument('--meeting-catalog', type=Path)
    meetings.add_argument('--meeting-source', type=Path)
    parser.add_argument('--monthly-only', action='store_true')
    parser.add_argument('--attended-closer-credit', type=Path)
    args=parser.parse_args();sys.path.insert(0,str(args.mtd_root/'v2'))
    from build import CloseReader,build_dataset,load_api_key
    from outcome_core import ReportingReader,scheduled_dataset,occurred_dataset
    from rep_cancellation_source import canceled_first_calls
    from outcome_public import apply_occurred_mtd
    from reporting import ReportPeriod
    from sales_reporting_calendar import week_end
    from publish_shadow import public_data
    if args.render_only:
        canonical=json.loads((args.output/'canonical.json').read_text())
        render_page(canonical['mtd'],args.mtd_root,args.output/'mtd.html');return
    cutoff=datetime.fromisoformat(args.cutoff)
    if cutoff.tzinfo is None:raise ValueError('Cutoff requires timezone')
    roster=json.loads(args.roster.read_text());names=[r['name'] for r in roster]
    ids=[row['close_user_id'] for row in roster]
    if len(set(names))!=len(names) or len(set(ids))!=len(ids):raise ValueError('Duplicate active closer')
    cutoff = cutoff.astimezone(PACIFIC)
    month_start = cutoff.date().replace(day=1)
    weeks = () if args.monthly_only else week_starts(cutoff)
    second_start = (cutoff - timedelta(microseconds=1)).date() - timedelta(days=13)
    earliest = min((month_start, *weeks))
    meeting_rows = SharedCloseMeetings.read(args.meeting_source).rows if args.meeting_source else None
    reader = ReportingReader(CloseReader(load_api_key()).get, earliest, cutoff, meetings=meeting_rows)
    roster = reader.bind_active_closers(roster)
    display_roster = dashboard_closer_roster(roster)
    attendance = json.loads(args.attended_closer_credit.read_text()) if args.attended_closer_credit else {}
    roster_names = {row['close_user_id']: row['name'] for row in roster}
    shared_closer_ids = frozenset(ids)
    raw = build_dataset(reader, cutoff, month_start, include_live_transfers=True,
                        shared_closer_ids=shared_closer_ids)
    witness = booking_witness(raw)
    witness_bytes = json.dumps(witness, sort_keys=True, separators=(',', ':')).encode()
    transfer_count = sum(row.get('booking_kind') == 'live_transfer' for row in witness)
    vp_booking_verification = {'source_cutoff':cutoff.isoformat(), 'meeting_count':len(witness) - transfer_count,
                               'live_transfer_count':transfer_count, 'booking_count':len(witness),
                               'membership_sha256':hashlib.sha256(witness_bytes).hexdigest()}
    scheduled_all = scheduled_dataset(reader, shared_closer_ids=shared_closer_ids)
    apply_attended_closer(scheduled_all, attendance, roster_names)
    scheduled = scheduled_between(scheduled_all, month_start, cutoff)
    occurred = occurred_dataset(scheduled)
    recognized_closers = shared_closer_ids | frozenset(
        row['appointment_closer'] for row in scheduled_all['rows'] if row.get('appointment_closer'))
    canceled = canceled_first_calls(reader, scheduled_all['rows'],
                                   datetime.combine(earliest, time.min, PACIFIC), recognized_closers)
    if 'won_rows' not in raw:raise ValueError('MTD authority needs the shared snapshot interface')
    args.output.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=args.output, delete=False) as private_booking_rows:
        private_booking_rows.write(witness_bytes)
    Path(private_booking_rows.name).replace(args.output/'vp-meetings.private.json')
    if args.meeting_catalog:
        # Pass only the projected meeting fields to Rep through the private working directory.
        with tempfile.NamedTemporaryFile(mode='w', dir=args.meeting_catalog.parent, delete=False) as catalog:
            json.dump(reader.meetings, catalog, separators=(',', ':'))
        Path(catalog.name).replace(args.meeting_catalog)
    with tempfile.TemporaryDirectory() as temp:
        source=Path(temp)/'raw.json';source.write_text(json.dumps(raw));mtd=apply_occurred_mtd(public_data(source),occurred,scheduled)
    mtd['view']={'key':cutoff.strftime('%Y-%m'),'kind':'month','month':cutoff.strftime('%Y-%m'),'start':cutoff.date().replace(day=1).isoformat(),'end':cutoff.date().isoformat(),'end_exclusive':(cutoff.date().replace(day=28)+timedelta(days=4)).replace(day=1).isoformat(),'frozen':False,'label':cutoff.strftime('%B %Y')}
    mtd['metric_version']='calls-occurred.v1';mtd['source_cutoff']=cutoff.isoformat()
    mtd['vp_booking_verification'] = vp_booking_verification
    # Wins are independent of meetings. Reuse the existing authority for the
    # previous-month tail when a supported week extends before this month.
    raw_wins = raw['won_rows']
    if earliest < month_start:
        start_of_month = datetime.combine(month_start, time.min, PACIFIC)
        raw_wins = earlier_won_rows(reader, earliest, start_of_month) + raw_wins
    opportunities = cash_evidence(reader, raw_wins, earliest, cutoff)
    monthly_ids = {row['opportunity_id'] for row in raw['won_rows']}
    opps = [row for row in opportunities if row['id'] in monthly_ids]
    verified_sources = (
        'build.py', 'aggregates.py', 'outcome_core.py', 'outcome_public.py', 'rules.json',
        'vp_booking_history.py', 'lane2_mtd_shared_source.py', 'lane2_booking_evidence.py',
        'reviewed_live_transfer.py', 'live_handoff_rules.py', 'sales_reporting_calendar.py',
        'reviewed_lane2_appointments.py', 'reviewed_lane2_appointments.json',
        'rep_cancellation_source.py',
    )
    versions = {name: hashlib.sha256((args.mtd_root/'v2'/name).read_bytes()).hexdigest()
                for name in verified_sources}
    versions['vp_booking_verification']=vp_booking_verification
    canonical={'source_versions':{'mtd':versions},'cutoff':cutoff.isoformat(),'rules_version':raw['rules_version'],'roster':display_roster,'mtd':mtd,'scheduled_rows':scheduled['rows'],'occurred_rows':occurred['rows'],'opportunities':opps,'user_map':reader.user_map}
    canonical['qualified_win_basis'] = QUALIFIED_LEAD_FIELD
    canceled_dataset = {'rows': canceled}
    canonical['canceled_first_calls'] = scheduled_between(canceled_dataset, month_start, cutoff)['rows']
    canonical['close_meeting_outcomes'] = {
        row['id']: row.get('label') or row.get('name') or ''
        for row in reader.pages('outcome/') if row.get('id')
    }
    # Keep the existing report's authority unchanged when the rolling cohort
    # reaches earlier than its selected reporting periods.
    second_all = scheduled_all
    if second_start < earliest:
        second_reader = ReportingReader(reader.get, second_start, cutoff, meetings=reader.meetings)
        second_reader.bind_active_closers(roster)
        second_all = scheduled_dataset(second_reader, shared_closer_ids=shared_closer_ids)
        apply_attended_closer(second_all, attendance, roster_names)
    second_scheduled = scheduled_between(second_all, second_start, cutoff)
    canonical['second_call_scope'] = {
        'scheduled_rows': second_scheduled['rows'],
        'occurred_rows': occurred_dataset(second_scheduled)['rows'],
    }
    canonical['weeks'] = {}
    mtd['weeks'] = {}
    for start in weeks:
        period = week_metadata(start, cutoff)
        period_cutoff = datetime.fromisoformat(period['end_exclusive'])
        week_scheduled = scheduled_between(scheduled_all, start, period_cutoff)
        week_occurred = occurred_dataset(week_scheduled)
        weekly = weekly_canonical(
            period, week_scheduled, week_occurred, opportunities,
            user_map=reader.user_map, roster=display_roster, cutoff=cutoff,
            rules_version=raw['rules_version'],
        )
        weekly['canceled_first_calls'] = scheduled_between(canceled_dataset, start, period_cutoff)['rows']
        weekly['qualified_win_basis'] = QUALIFIED_LEAD_FIELD
        try:
            raw_week = build_dataset(reader, period_cutoff, start, include_live_transfers=True,
                                     evidence_cutoff=cutoff, shared_closer_ids=shared_closer_ids)
        except HTTPError as error:
            if not past_week_reconciliation_pending(error, period):
                raise
            # Rep and Manager weekly figures come from the reconciled month-to-date
            # data; only this closed week's MTD page is withheld and marked unconfirmed.
            print(json.dumps({'event': 'mtd_week_unconfirmed', 'week': period['key'],
                              'reason': 'booking_snapshot_reconciliation_pending'}), file=sys.stderr, flush=True)
            mtd.setdefault('unconfirmed_weeks', []).append(period['key'])
            canonical['weeks'][period['key']] = weekly
            continue
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)/'raw.json'
            source.write_text(json.dumps(raw_week))
            report = apply_occurred_mtd(public_data(source), week_occurred, week_scheduled)
        expected = weekly['mtd']['totals']
        if any(report['totals'][metric] != expected[metric] for metric in
               ('occurred_calls', 'showed', 'qualified', 'qualified_shown', 'closed_won', 'revenue')):
            raise ValueError('MTD weekly display metrics diverged from the joint scorecard')
        view = ReportPeriod('week', start, week_end(start), f'week-{start}').view(cutoff)
        mtd['weeks'][period['key']] = {**report, 'view': view, 'metric_version': 'calls-occurred.v1'}
        canonical['weeks'][period['key']] = weekly
    canonical['close_rate_sources'] = collect_close_rate_sources(reader, canonical)
    if os.environ.get('REP_PIP_CLOSE_RATE_ENABLED') == '1':
        import build as pip_authority
        from pip_close_rate_report import read_pip_evidence, write_pip_evidence
        from requests import RequestException
        path = args.output/'pip-close-rate.private.json'
        try:
            read_pip_evidence(reader, canonical, pip_authority, path)
        except (RequestException, RuntimeError) as error:
            if isinstance(error, RuntimeError) and not str(error).startswith('Close API kept rate limiting GET '):
                raise
            print('PIP booking source unavailable for this cutoff', file=sys.stderr, flush=True)
            write_pip_evidence(path, {'cutoff': canonical['cutoff'], 'source_unavailable': True})
    (args.output/'canonical.json').write_text(json.dumps(canonical,indent=2)+'\n');(args.output/'canonical.json').chmod(0o600)
    (args.output/'mtd.json').write_text(json.dumps(mtd,indent=2)+'\n')
    render_page(mtd,args.mtd_root,args.output/'mtd.html')
    print(json.dumps({'cutoff':cutoff.isoformat(),'calls':len(occurred['rows']),'wins':len(opps)}))

def earlier_won_rows(reader, start, cutoff):
    from build import fetch_lead, fetch_won_opportunities, reportable_won_opportunities, safe_money, yes

    rows = []
    leads = {}
    for opportunity in reportable_won_opportunities(fetch_won_opportunities(reader, start, cutoff)):
        lead_id = str(opportunity["lead_id"])
        if lead_id not in leads:
            leads[lead_id] = fetch_lead(reader, lead_id)
        lead = leads[lead_id]
        rows.append({
            "opportunity_id": opportunity.get("id"),
            "lead_id": lead_id,
            "lead_name": lead.get("display_name") or "Unknown lead",
            "lead_qualified": yes(lead.get("qualified")),
            "owner": opportunity.get("user_id"),
            "revenue": safe_money(opportunity.get("value")),
        })
    return rows


def cash_evidence(reader, raw_wins, start, cutoff):
    opportunity_rows = reader.pages('opportunity/', {
        'status_type': 'won', 'date_won__gte': start.isoformat(),
        'date_won__lte': (cutoff - timedelta(microseconds=1)).date().isoformat(),
        '_fields': 'id,lead_id,lead_name,user_id,date_won,pipeline_id,custom.cf_JP6Zdnv1ClODfctK5iwY9XseSeXEE9ZXbyopPw45OqZ',
    })
    by_id = {row['id']: row for row in opportunity_rows}
    result = []
    for row in raw_wins:
        opportunity = by_id.get(row['opportunity_id'])
        if opportunity is None:
            raise ValueError('Included win missing from cash evidence')
        if opportunity['lead_id'] != row['lead_id'] or opportunity['user_id'] != row['owner']:
            raise ValueError('Won evidence identity changed during read')
        result.append({**opportunity, 'lead_name': row['lead_name'],
                       'lead_qualified': row['lead_qualified'], 'reporting_revenue': row['revenue']})
    return result


if __name__=='__main__':main()
