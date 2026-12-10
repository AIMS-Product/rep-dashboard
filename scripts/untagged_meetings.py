"""Meetings actionable in Close's Closers | Missing Meeting Outcomes view."""

from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")


def untagged_meetings(meetings, roster, cutoff):
    """Return one row per Close meeting ID, credited to the assigned rep."""
    items = {}
    for meeting in meetings:
        owner = meeting.get("user_id")
        if owner not in roster or meeting.get("status") != "completed" or meeting.get("outcome_id"):
            continue
        starts_at = meeting.get("starts_at")
        if not starts_at:
            continue
        start = datetime.fromisoformat(starts_at)
        if start >= cutoff:
            continue
        source_id = meeting["id"]
        row = {"activity_id": source_id, "owner_id": owner, "starts_at": start.isoformat()}
        if source_id in items and items[source_id] != row:
            raise ValueError("Conflicting attribution for an untagged Close meeting")
        items[source_id] = row
    return sorted(items.values(), key=lambda item: (item["starts_at"], item["activity_id"]))
