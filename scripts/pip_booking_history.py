"""Read and apply Close meeting history for the Rep Scorecard booking denominator."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone

MEETING_FIELDS = {
    "id", "lead_id", "user_id", "title", "date_created", "date_updated",
    "starts_at", "status", "outcome_id", "calendar_event_uids",
    "provider_calendar_event_id", "provider_calendar_type",
}
ANCHOR_FIELDS = {"starts_at", "user_id", "lead_id", "calendar_event_uids", "provider_calendar_event_id", "title"}
PAGE_LIMIT = 500


def event_time(raw):
    stamp = datetime.fromisoformat(raw)
    return stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).astimezone(timezone.utc)


def capture_meeting_history(reader, start, cutoff):
    """Project only fields needed for replay. The Close reader issues GETs."""
    for action in ("updated", "deleted"):
        filters = {"object_type": "activity.meeting", "action": action, "_limit": 50}
        params = {**filters, "date_updated__gte": start.isoformat(),
                  "date_updated__lt": cutoff.astimezone(timezone.utc).isoformat()}
        seen = set()
        for _ in range(PAGE_LIMIT):
            page = reader.get("event/", params)
            events, cursor = page["data"], page["cursor_next"]
            if not isinstance(events, list) or (cursor and (cursor in seen or not events)):
                raise ValueError(f"Invalid Close meeting {action} pagination")
            exhausted = False
            for event in events:
                if event["object_type"] != "activity.meeting" or event["action"] != action:
                    raise ValueError(f"Wrong Close meeting {action} evidence")
                stamp = event_time(event["date_updated"])
                if stamp < start:
                    exhausted = True
                if not start <= stamp < cutoff:
                    continue
                changed = set(event.get("changed_fields") or [])
                if action == "updated" and not changed.intersection(ANCHOR_FIELDS):
                    continue
                before, after = event.get("previous_data") or {}, event.get("data") or {}
                if not before or (action == "updated" and not after):
                    raise ValueError("Close meeting revision is missing an evidence image")
                yield {
                    "activity_id": event["object_id"], "event_id": event["id"],
                    "when": stamp.isoformat(), "action": action,
                    "before": {key: value for key, value in before.items() if key in MEETING_FIELDS},
                    "after": {key: value for key, value in after.items() if key in MEETING_FIELDS},
                }
            if exhausted or not cursor:
                break
            seen.add(cursor)
            params = {**filters, "_cursor": cursor}
        else:
            raise ValueError(f"Close meeting {action} history did not reach the requested start")


def restore_booking_history(catalog, events):
    rows = {row["id"]: row for row in catalog}
    revisions = defaultdict(list)
    for event in events:
        revisions[event["activity_id"]].append(event)
    for identity, history in revisions.items():
        history.sort(key=lambda event: (event["when"], event["event_id"]))
        newest = history[-1]
        if newest["action"] == "deleted":
            # A deletion may have occurred after the captured catalog refresh.
            rows[identity] = {**newest["before"], "id": identity, "status": "canceled"}
        if identity not in rows:
            continue
        current = rows[identity]
        original = dict(current)
        for event in reversed(history):
            original.update(event["before"])
        if not original.get("starts_at") or not original.get("date_created"):
            continue
        # Moving or reassigning an existing appointment never moves its original
        # close-rate credit. Keep all witnessed calendar keys for replacement joins.
        rows[identity] = {**current,
                          "_original": original,
                          "_calendar_history": [image for event in history for image in (event["before"], event["after"])],
                          "_deleted": newest["action"] == "deleted"}
    return list(rows.values())


def deleted_lead_image(events, lead_id, cutoff):
    """Use the last full lead image preceding deletion when the lead GET is gone."""
    candidates = []
    for event in events:
        if event.get("action") != "deleted":
            continue
        stamp = event_time(event["date_updated"])
        previous = event.get("previous_data") or {}
        if stamp < cutoff and previous.get("id") == lead_id:
            candidates.append((stamp, previous))
    return max(candidates, key=lambda candidate: candidate[0])[1] if candidates else None


def history_start(cutoff):
    # Retain enough origin evidence to apply the same-lead lookback at the
    # beginning of a rolling window. Retained catalog rows supply older copies.
    return cutoff.astimezone(timezone.utc) - timedelta(days=29)
