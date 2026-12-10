"""Select QA evaluations on the recorded Avoma meeting outcome."""

from collections import defaultdict
from datetime import datetime

QUALIFYING_OUTCOMES = {"qualified", "one call close"}
QUALIFICATION_BASIS = "avoma_meeting_outcome"


def qualified_evaluations(evaluations, meetings):
    if evaluations is None or meetings is None:
        return None
    labels = defaultdict(set)
    for meeting in meetings:
        outcome = meeting.get("outcome")
        label = outcome.get("label") if isinstance(outcome, dict) else outcome
        if meeting.get("uuid") and isinstance(label, str) and label.strip():
            labels[meeting["uuid"]].add(" ".join(label.casefold().split()))
    qualified = {identity for identity, outcomes in labels.items() if outcomes <= QUALIFYING_OUTCOMES}
    return [row for row in evaluations if (row.get("meeting") or {}).get("uuid") in qualified]


def linked_meetings(evaluations, api_key, start, cutoff):
    from avoma_scores import fetch_avoma_evaluations, fetch_avoma_meeting

    meeting_ids, addresses = set(), set()
    for row in evaluations:
        meeting = row.get("meeting") or {}
        if not meeting.get("uuid") or not meeting.get("start_at"):
            continue
        try:
            scheduled_at = datetime.fromisoformat(meeting["start_at"].replace("Z", "+00:00"))
        except ValueError:
            continue
        if scheduled_at.tzinfo is None or not start <= scheduled_at < cutoff:
            continue
        meeting_ids.add(meeting["uuid"])
        email = (row.get("scored_for") or {}).get("email")
        if email:
            addresses.add(email.strip().casefold())
    if not meeting_ids:
        return []
    meetings = fetch_avoma_evaluations(api_key, start, cutoff, resource="meetings",
                                       attendee_emails=sorted(addresses), stop_after_ids=meeting_ids)
    listed_ids = {meeting.get("uuid") for meeting in meetings}
    for meeting_id in sorted(meeting_ids - listed_ids):
        meeting = fetch_avoma_meeting(api_key, meeting_id)
        if not isinstance(meeting, dict) or meeting.get("uuid") != meeting_id:
            raise RuntimeError("Avoma did not return the meeting linked to a QA evaluation")
        meetings.append(meeting)
    return meetings


def fetch_qualified_evaluations(api_key, start, cutoff, *, audit_path=None):
    from avoma_scores import SCORECARD_TEMPLATE, fetch_avoma_evaluations

    evaluations = fetch_avoma_evaluations(api_key, start, cutoff, audit_path=audit_path)
    if evaluations is None:
        return None, None
    evaluations = [row for row in evaluations if row.get("scorecard_template_name") == SCORECARD_TEMPLATE]
    meetings = linked_meetings(evaluations, api_key, start, cutoff)
    return qualified_evaluations(evaluations, meetings), evaluations
