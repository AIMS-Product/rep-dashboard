#!/usr/bin/env python3
"""Build, validate and stage all three dashboards; publication is an explicit operation."""
import argparse,json,os,subprocess,sys,tempfile,shutil,hashlib
from contextlib import nullcontext
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from shared_sales_release import stage_release,accept_release,rollback_release
from build_adherence_preview import load_env_value
from rep_conversion import attach_conversion
from shared_sales_contract import dashboard_closer_roster

SCRIPTS=Path(__file__).resolve().parent


def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='command',required=True)
    build=sub.add_parser('build');build.add_argument('--mtd-root',type=Path,required=True);build.add_argument('--manager-root',type=Path,required=True);build.add_argument('--manager-base',type=Path,required=True);build.add_argument('--output',type=Path,required=True)
    build.add_argument('--base',type=Path);build.add_argument('--reuse-enrichment',action='store_true');build.add_argument('--env-file',type=Path)
    build.add_argument('--cutoff',default=None);build.add_argument('--private-work-dir',type=Path);build.add_argument('--canonical',type=Path)
    build.add_argument('--meeting-source', type=Path, help='Use a private, complete Close meeting snapshot')
    build.add_argument('--closer-roster', type=Path, help='Use the pinned Steel Trap closer roster')
    build.add_argument('--attended-closer-credit', type=Path, help='Use verified private attendance receipts')
    build.add_argument('--independent-meeting-reads', action='store_true', help='Use separate Close meeting reads for comparison')
    accept=sub.add_parser('accept');accept.add_argument('--stage',type=Path,required=True);accept.add_argument('--site-root',type=Path,required=True)
    rollback=sub.add_parser('rollback');rollback.add_argument('--site-root',type=Path,required=True);rollback.add_argument('--release-id',required=True)
    args=parser.parse_args()
    if args.command=='accept':print(json.dumps(accept_release(args.stage,args.site_root)));return
    if args.command=='rollback':print(json.dumps(rollback_release(args.site_root,args.release_id)));return
    if args.meeting_source and (args.canonical or args.reuse_enrichment or args.independent_meeting_reads):
        raise ValueError('A shared meeting source requires a fresh joint reporting build')
    cutoff=datetime.fromisoformat(args.cutoff) if args.cutoff else datetime.now(ZoneInfo('America/Los_Angeles'))
    if cutoff.tzinfo is None:raise ValueError('Cutoff must have timezone')
    cutoff=cutoff.astimezone(ZoneInfo('America/Los_Angeles'))
    if cutoff>datetime.now(cutoff.tzinfo):raise ValueError('Future cutoff is not permitted')
    env=os.environ.copy()
    for key in ['CLOSE_API_KEY','AVOMA_API_KEY']:
        value=load_env_value([args.env_file] if args.env_file else [],key)
        if value:env[key]=value
    mtd_env={key:value for key,value in env.items() if key!='AVOMA_API_KEY'}
    base=json.loads(args.base.read_text()) if args.base else None
    if not args.closer_roster:
        parser.error('--closer-roster is required for a sales build')
    roster_pin = json.loads(args.closer_roster.read_text())
    roster = [{'name': row['name'], 'close_user_id': row['closeUserId']} for row in roster_pin['members']]
    if base is not None:
        base['reps'] = dashboard_closer_roster(base['reps'], identity_key='rep_owner_id')
        if {row['rep_owner_id'] for row in base['reps']} != {row['close_user_id'] for row in dashboard_closer_roster(roster)}:
            raise ValueError('Rep base and the pinned dashboard roster differ')
    if args.private_work_dir:
        args.private_work_dir.mkdir(parents=True,exist_ok=True);args.private_work_dir.chmod(0o700)
        if args.output.resolve().is_relative_to(args.private_work_dir.resolve()) or args.private_work_dir.resolve().is_relative_to(args.output.resolve()):raise ValueError('Private inputs and public stage must be separate')
    context=nullcontext(str(args.private_work_dir)) if args.private_work_dir else tempfile.TemporaryDirectory(prefix='shared-sales-private-')
    manager_version=hashlib.sha256((args.manager_root/'dashboard-template.html').read_bytes()).hexdigest()
    manager_sources={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (args.manager_root/'scripts').glob('*.py')}
    versions={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in SCRIPTS.glob('*.py')}
    with context as private:
        private=Path(private);roster_path=private/'roster.json';roster_path.write_text(json.dumps(roster))
        canonical_path = private / 'canonical.json'
        meeting_args = []
        mtd_meeting_args = []
        if args.meeting_source:
            mtd_meeting_args = ['--meeting-source', str(args.meeting_source)]
            meeting_args = ['--meeting-catalog', str(args.meeting_source)]
        elif not (args.canonical or args.reuse_enrichment or args.independent_meeting_reads):
            meeting_args = ['--meeting-catalog', str(private/'meetings.private.json')]
            mtd_meeting_args = meeting_args
        if args.canonical:
            for name in ['canonical.json','mtd.html']:
                source=args.canonical.parent/name
                if source.resolve()!=(private/name).resolve():shutil.copyfile(source,private/name)
            imported = json.loads(canonical_path.read_text())
            for scope in (imported, *imported.get('weeks', {}).values()):
                scope['roster'] = dashboard_closer_roster(scope['roster'])
            canonical_path = private / 'dashboard-canonical.json'
            canonical_path.write_text(json.dumps(imported))
            canonical_path.chmod(0o600)
            subprocess.run([sys.executable,str(SCRIPTS/'build_shared_mtd.py'),'--mtd-root',str(args.mtd_root),'--roster',str(roster_path),'--cutoff',cutoff.isoformat(),'--output',str(private),'--render-only'],check=True,env=mtd_env)
        else:
            period_args = ['--monthly-only'] if args.reuse_enrichment else []
            if args.attended_closer_credit:
                period_args.extend(('--attended-closer-credit', str(args.attended_closer_credit)))
            subprocess.run([sys.executable,str(SCRIPTS/'build_shared_mtd.py'),'--mtd-root',str(args.mtd_root),'--roster',str(roster_path),'--cutoff',cutoff.isoformat(),'--output',str(private),*mtd_meeting_args,*period_args],check=True,env=mtd_env)
        cmd=[sys.executable,str(SCRIPTS/'build_shared_rep.py'),'--canonical',str(canonical_path),'--output',str(private/'rep.json'),*meeting_args]
        if base is not None:
            display_base = private / 'rep-base.json'
            display_base.write_text(json.dumps(base))
            display_base.chmod(0o600)
            cmd += ['--base', str(display_base)]
        if args.reuse_enrichment:cmd+=['--reuse-enrichment']
        subprocess.run(cmd,check=True,env=env)
        cmd=[sys.executable,str(SCRIPTS/'build_shared_manager.py'),'--manager-root',str(args.manager_root),'--canonical',str(canonical_path),'--rep',str(private/'rep.json'),'--base',str(args.manager_base),'--output',str(private)]
        if args.reuse_enrichment:cmd+=['--reuse-enrichment']
        subprocess.run(cmd,check=True,env=env)
        canonical=json.loads(canonical_path.read_text());rep=json.loads((private/'rep.json').read_text())
        attach_conversion(rep, canonical)
        after={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in SCRIPTS.glob('*.py')}
        if manager_version!=hashlib.sha256((args.manager_root/'dashboard-template.html').read_bytes()).hexdigest():raise ValueError('Manager source changed during build')
        if manager_sources!={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (args.manager_root/'scripts').glob('*.py')}:raise ValueError('Manager operating source changed during build')
        if after!=versions:raise ValueError('Reporting source changed during the build')
        canonical.setdefault('source_versions',{})['rep']=versions
        canonical['source_versions']['closer_roster_revision']=roster_pin['revision']
        canonical['source_versions']['manager_template']=manager_version
        canonical['source_versions']['manager_operating']=manager_sources
        for key, week in canonical['mtd'].get('weeks', {}).items():
            week['html'] = (private/f'mtd-week-{key}.html').read_text()
        canonical['source_versions']['rep_template']=hashlib.sha256((SCRIPTS.parent/'index.html').read_bytes()).hexdigest()
        if os.environ.get('REP_PIP_CLOSE_RATE_ENABLED') == '1':
            from pip_close_rate_report import attach_pip_reports
            evidence = json.loads((private/'pip-close-rate.private.json').read_text())
            attach_pip_reports(rep, canonical, evidence)
        details_file = private/'rep-followup.private.json'
        manifest=stage_release(rep,canonical['mtd'],canonical,(private/'mtd.html').read_text(),args.output,manager=json.loads((private/'manager.json').read_text()),manager_html=(private/'manager.html').read_text(),
                               rep_followup=details_file.read_bytes() if 'sales_followup' in rep else None)
        print(json.dumps({'release_id':manifest['release_id'],'cutoff':manifest['cutoff'],'parity':manifest['parity']}))

if __name__=='__main__':main()
