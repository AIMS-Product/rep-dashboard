"""Enrich the rep dashboard with Avoma scores for qualified calls."""
from collections import defaultdict
from pathlib import Path

from datetime import datetime

from avoma_scores import PACIFIC, avoma_step_catalog, score_for_close_email, summarize_avoma_scores
from rep_scorecard_qa import QUALIFICATION_BASIS, fetch_qualified_evaluations
from build_adherence_preview import CloseClient, load_env_value


ROOT = Path(__file__).resolve().parents[1]
ENV_PATHS = [ROOT.parent / '.env', ROOT / '.env']


def add_avoma_scores_to_dashboard(dashboard, *, as_of=None, audit_path=None):
    cutoff = as_of.astimezone(PACIFIC) if as_of else datetime.now(PACIFIC)
    start = cutoff.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    capture = capture_avoma_qa(start, cutoff, audit_path)
    return apply_period_avoma_qa(dashboard, capture, start, cutoff, cutoff)


def capture_avoma_qa(start, cutoff, audit_path):
    evaluations, rubric_evaluations = fetch_qualified_evaluations(
        load_env_value(ENV_PATHS, 'AVOMA_API_KEY'), start, cutoff, audit_path=audit_path,
    )
    emails = close_user_emails() if evaluations is not None else {}
    return evaluations, rubric_evaluations, emails, avoma_step_catalog(rubric_evaluations)


def apply_period_avoma_qa(dashboard, capture, start, end, cutoff):
    qualified, evaluations, emails, steps = capture
    scores, metadata = summarize_avoma_scores(qualified, start, end, cutoff)
    all_scores, _ = summarize_avoma_scores(evaluations, start, end, cutoff)
    metadata.update(qualification_basis=QUALIFICATION_BASIS, steps=steps)
    return apply_avoma_scores(dashboard, scores, metadata, emails, all_scores)


def close_user_emails():
    close_key = load_env_value(ENV_PATHS, 'CLOSE_API_KEY')
    if not close_key:
        raise RuntimeError('CLOSE_API_KEY is required to match Avoma scores to dashboard reps')
    return {user['id']: str(user.get('email') or '').strip().casefold()
            for user in CloseClient(close_key).paginate('/user/', {'_fields': 'id,email'})}


def apply_avoma_scores(dashboard, scores, metadata, emails, all_scores):
    for rep in dashboard.get('reps', []):
        email = emails.get(rep.get('rep_owner_id'), '')
        score = score_for_close_email(scores, email)
        rep['qa_score'] = score.get('score')
        rep['qa_score_count'] = score.get('count', 0)
        rep['qa_steps'] = score.get('steps', {})
        rep['qa_all'] = score_for_close_email(all_scores, email) or {'score': None, 'count': 0, 'steps': {}}
    dashboard['qa_score_meta'] = metadata
    return summarize_team_qa(dashboard)


def combine_qa_scores(rows):
    weighted, count = 0, 0
    step_totals = defaultdict(float)
    step_counts = defaultdict(int)
    for row in rows:
        if row['score'] is not None:
            weighted += row['score'] * row['count']
            count += row['count']
        for step_id, step in row['steps'].items():
            step_totals[step_id] += step['score'] * step['count']
            step_counts[step_id] += step['count']
    return {
        'score': weighted / count if count else None,
        'count': count,
        'steps': {step_id: {'score': step_totals[step_id] / step_count, 'count': step_count}
                  for step_id, step_count in step_counts.items() if step_count},
    }


def summarize_team_qa(dashboard):
    reps = dashboard['reps']
    qualified = combine_qa_scores({'score': rep.get('qa_score'), 'count': rep.get('qa_score_count', 0),
                                   'steps': rep.get('qa_steps', {})} for rep in reps)
    dashboard['team_qa_score'] = qualified['score']
    dashboard['team_qa_score_count'] = qualified['count']
    dashboard['team_qa_steps'] = qualified['steps']
    if any('qa_all' in rep for rep in reps):
        dashboard['team_qa_all'] = combine_qa_scores(rep['qa_all'] for rep in reps if 'qa_all' in rep)
    return dashboard
