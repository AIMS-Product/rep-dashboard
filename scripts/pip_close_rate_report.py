"""Project verified Close booking and win evidence into the Rep dashboard."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
import json
import re

from pip_booking_history import capture_meeting_history, deleted_lead_image, history_start, restore_booking_history
from rep_close_rate import PACIFIC, THRESHOLDS, TRAILING_DAYS, build_windows, instant


RULES_VERSION = "rep-close-rate.unique-booked-leads.v1"
CANCEL_PREFIX = re.compile(r"^\s*[\[(]?cancell?ed\b[\s\])\-–—:]*", re.I)
SCOPE_LOOKBACK = timedelta(days=30)


def require_verified_pip_release(rep):
    """Keep the last accepted dashboard when the enabled metric lacks verified evidence."""
    for period, view in (("month", rep), *rep.get("weeks", {}).items()):
        report = view.get("pip_close_rate", {})
        if report.get("status") != "verified_scope" or report.get("unresolved_candidates") != 0:
            raise ValueError(f"Rep Scorecard booking evidence is unverified for {period}")


def report_views(canonical):
    cutoff = instant(canonical["cutoff"])
    views = {"month": (cutoff.date().replace(day=1), cutoff)}
    views.update({key: (date.fromisoformat(scope["period"]["start"]), instant(scope["period"]["end_exclusive"]))
                  for key, scope in canonical.get("weeks", {}).items()})
    return views


def earliest_reporting_day(views):
    return min(min(start, (cutoff - timedelta(microseconds=1)).date() - timedelta(days=TRAILING_DAYS - 1))
               for start, cutoff in views.values())


def classified_candidates(catalog, events, canonical, authority, lead_fields):
    """Keep scope separate from outcome and preserve original appointment evidence."""
    from aggregates import VP_BOOKING_CLOSERS, vp_appointment_bookings

    cutoff = instant(canonical["cutoff"])
    earliest = earliest_reporting_day(report_views(canonical))
    lower = datetime.combine(earliest - SCOPE_LOOKBACK, time.min, PACIFIC)
    users = canonical["user_map"]
    approved = {row["meeting_id"]: row for scope in (canonical, *canonical.get("weeks", {}).values())
                for row in scope["scheduled_rows"]}
    roster = {row["close_user_id"]: row["name"] for row in canonical["roster"] if "close_user_id" in row}
    if not roster and canonical["roster"]:
        roster_names = {row["name"] for row in canonical["roster"]}
        roster = {uid: name for uid, name in users.items() if name in roster_names}
    labels = canonical["close_meeting_outcomes"]
    verified, pending = [], []
    for current in restore_booking_history(catalog, events):
        origin = current.get("_original", current)
        starts, booked = authority.parse_time(origin.get("starts_at")), authority.parse_time(origin.get("date_created"))
        if not starts or not booked or booked >= cutoff or not current.get("lead_id"):
            continue
        latest_start = authority.parse_time(current.get("starts_at")) or starts
        if max(starts, latest_start) < lower or min(starts, latest_start) >= cutoff:
            continue
        accepted = approved.get(current["id"])
        original_title = CANCEL_PREFIX.sub("", origin.get("title") or "")
        titled = {**origin, "title": original_title}
        bucket_hint = authority.preliminary_bucket(titled)
        if not bucket_hint and not accepted:
            continue
        if not accepted and not any(users.get(image.get("user_id")) in VP_BOOKING_CLOSERS for image in (origin, current)):
            continue
        lead = current["lead_id"]
        details = lead_fields.get(lead)
        # Published first-call identity already supplies a witnessed scope and
        # reviewed credit. An actual history revision can supply the origin.
        if accepted and "_original" not in current:
            booked = instant(accepted["booked_at"])
            starts = instant(accepted["starts_at"])
            owner = accepted["appointment_closer"]
        elif accepted and 'original_process_closer' in accepted:
            owner = accepted['appointment_closer']
        elif accepted:
            owner = origin.get("user_id") or accepted["appointment_closer"]
        elif not details or details.get("missing"):
            pending.append({"activity_id": current["id"], "lead_id": lead,
                            "needs_contacts": bucket_hint == "Social DMs",
                            "original_day": starts.astimezone(PACIFIC).date().isoformat(),
                            "latest_day": latest_start.astimezone(PACIFIC).date().isoformat()})
            continue
        else:
            bucket, _, _ = authority.title_bucket(titled, details)
            if not bucket:
                if bucket_hint == "Social DMs" and not details.get("contacts"):
                    pending.append({"activity_id": current["id"], "lead_id": lead,
                                    "needs_contacts": True,
                                    "original_day": starts.astimezone(PACIFIC).date().isoformat(),
                                    "latest_day": latest_start.astimezone(PACIFIC).date().isoformat()})
                continue
            owner = origin.get("user_id")
            candidate = {"business_line": details["business_line"], "appointment_closer": owner,
                         "bucket": bucket, "booked_date_pt": booked.astimezone(PACIFIC).date().isoformat()}
            if not vp_appointment_bookings([candidate], users):
                continue
        label = labels.get(current.get("outcome_id"), "").strip().casefold()
        if label == "rescheduled" or starts != latest_start:
            outcome = "rescheduled"
        elif current.get("_deleted") or authority.cancellation(current, label) or CANCEL_PREFIX.match(current.get("title") or ""):
            outcome = "canceled"
        else:
            outcome = {"completed": "show", "no show": "no_show"}.get(label, "other_booked")
        calendar = set()
        for image in (origin, current, *current.get("_calendar_history", ())):
            calendar.update(authority.calendar_keys(image))
        verified.append({
            "lead_id": lead, "activity_id": current["id"], "rep_id": owner,
            "booked_at": booked.isoformat(), "starts_at": starts.isoformat(),
            "outcome": outcome, "calendar_keys": sorted(calendar), "native_reschedule": label == "rescheduled",
        })
    return roster, verified, pending


def verify_replacements(bookings, reader, authority, cutoff):
    from vp_booking_history import booking_transitions, revisions

    grouped = defaultdict(list)
    by_digest = {sha256(row["activity_id"].encode()).hexdigest(): row for row in bookings}
    for review in authority.RULES.get("reviewed_vp_replacements", ()):
        current = by_digest.get(review["activity_id_sha256"])
        previous = by_digest.get(review["previous_activity_id_sha256"])
        if current and previous and current["lead_id"] == previous["lead_id"]:
            current["replaces_activity_id"] = previous["activity_id"]
    for row in bookings:
        grouped[row["lead_id"]].append(row)

    pairs = {}
    for lead_id, rows in grouped.items():
        rows.sort(key=lambda row: (instant(row["booked_at"]), row["activity_id"]))
        pairs[lead_id] = [
            (prior, current) for prior, current in zip(rows, rows[1:])
            if prior["outcome"] in {"canceled", "rescheduled"}
            and 0 < (instant(current["booked_at"]) - instant(prior["booked_at"])).total_seconds() <= SCOPE_LOOKBACK.total_seconds()
            and not current.get("replaces_activity_id")
            and not {tuple(key) for key in prior["calendar_keys"]}.intersection(tuple(key) for key in current["calendar_keys"])
        ]
    pairs = {lead: candidates for lead, candidates in pairs.items() if candidates}
    if not pairs:
        return
    statuses = {row["id"]: row.get("label", "") for row in reader.pages("status/lead/")}

    def classify(lead_id):
        events = reader.lead_booking_events(lead_id)
        transitions = [{"id": row["activity_id"], "date_created": row["booked_at"]} for row in grouped[lead_id]]
        _, rescheduled = booking_transitions(events, transitions, authority.LEAD_OWNER_FIELD,
                                            statuses, authority.parse_time, cutoff)
        resets = [updated for _, updated, _, new, _, _, current in revisions(events, "status_id", before=cutoff)
                  if re.search(r"\b(lost|new)$", (current.get("status_label") or statuses.get(new, "")).strip(), re.I)]
        for prior, current in pairs[lead_id]:
            origin, replacement = instant(prior["booked_at"]), instant(current["booked_at"])
            if current["activity_id"] in rescheduled:
                current["replaces_activity_id"] = prior["activity_id"]
            elif prior["native_reschedule"] and not any(origin < reset <= replacement for reset in resets):
                current["replaces_activity_id"] = prior["activity_id"]

    with ThreadPoolExecutor(max_workers=authority.MAX_WORKERS) as workers:
        list(workers.map(classify, pairs))


def attach_pip_reports(rep, canonical, evidence):
    """Attach aggregate data only after matching the producer's period win totals."""
    if evidence["cutoff"] != canonical["cutoff"]:
        raise ValueError("PIP evidence has a different source cutoff")
    for key, (start, end) in report_views(canonical).items():
        view = rep if key == "month" else rep["weeks"][key]
        if evidence.get("source_unavailable"):
            view["pip_close_rate"] = {"version": RULES_VERSION, "source_cutoff": canonical["cutoff"],
                                      "thresholds": THRESHOLDS, "status": "unavailable"}
            continue
        report, proof = build_windows(evidence, end, start, known_through=canonical["cutoff"])
        chosen = report["selected"]["groups"]
        scope = canonical if key == "month" else canonical["weeks"][key]
        if set(proof["selected"]["team"]["wins"]) != {row["id"] for row in scope["opportunities"]}:
            raise ValueError(f"PIP win identities differ from the existing scorecard for {key}")
        if any(chosen[row["rep_owner_id"]]["wins"] != row["deals"] for row in view["reps"]):
            raise ValueError(f"PIP rep wins differ from the existing scorecard for {key}")
        cutoff = instant(end.isoformat())
        end_day = (cutoff - timedelta(microseconds=1)).date().isoformat()
        lower_day = min(report["selected"]["start"], report["trailing"]["start"])
        pending = [row for row in evidence["pending"]
                   if min(row["original_day"], row["latest_day"]) <= end_day
                   and max(row["original_day"], row["latest_day"]) >= lower_day]
        view["pip_close_rate"] = {
            "version": RULES_VERSION, "source_cutoff": canonical["cutoff"], "thresholds": THRESHOLDS,
            "status": "unavailable" if pending else "verified_scope", "unresolved_candidates": len(pending),
            **({} if pending else {name: report[name] for name in ("selected", "trailing")}),
        }
    return rep


def read_pip_evidence(reader, canonical, authority, path):
    cutoff = instant(canonical["cutoff"])
    views = report_views(canonical)
    events = list(capture_meeting_history(reader, history_start(cutoff), cutoff))
    roster, _, pending = classified_candidates(reader.meetings, events, canonical, authority, {})
    contact_ids = {row["lead_id"] for row in pending if row.get("needs_contacts")}

    def lead(lead_id):
        from requests import HTTPError
        try:
            result = authority.fetch_lead(reader, lead_id)
            if lead_id in contact_ids:
                result["contacts"] = authority.fetch_contacts(reader, lead_id)
            return result
        except HTTPError as error:
            if error.response is None or error.response.status_code != 404:
                raise
            from vp_booking_history import close_events
            image = deleted_lead_image(close_events(reader, lead_id, "lead"), lead_id, cutoff)
            if image is None:
                return {"id": lead_id, "missing": True}
            return {**authority.request_fields(image), "contacts": image.get("contacts", [])}

    with ThreadPoolExecutor(max_workers=authority.MAX_WORKERS) as workers:
        leads = {row["id"]: row for row in workers.map(lead, sorted({row["lead_id"] for row in pending}))}
    roster, bookings, pending = classified_candidates(reader.meetings, events, canonical, authority, leads)
    verify_replacements(bookings, reader, authority, cutoff)
    earliest = earliest_reporting_day(views)
    opportunities = authority.fetch_won_opportunities(reader, earliest, cutoff)
    excluded = set(authority.RULES.get("excluded_closers", ()))
    wins = [{"opportunity_id": row["id"], "lead_id": row["lead_id"], "rep_id": row["user_id"],
             "date_won": row["date_won"]} for row in opportunities
            if row.get("lead_id") and row.get("user_id") not in excluded
            and str(row.get("currency") or "").strip().upper() in ("", "USD")]
    source_start = datetime.combine(earliest, time.min, PACIFIC)
    source_ids = {row["lead_id"] for row in wins} | {
        row["lead_id"] for row in bookings if source_start <= instant(row["starts_at"]) < cutoff
    }
    missing = sorted(source_ids - leads.keys())
    with ThreadPoolExecutor(max_workers=authority.MAX_WORKERS) as workers:
        leads.update(zip(missing, workers.map(lead, missing)))
    evidence = {
        "cutoff": canonical["cutoff"], "roster": roster, "bookings": bookings, "pending": pending,
        "infer_replacements": False,
        "wins": wins,
        "lead_sources": {identity: (leads[identity].get("funnel") or "").strip() for identity in source_ids},
    }
    write_pip_evidence(path, evidence)
    return evidence


def write_pip_evidence(path, evidence):
    path = Path(path)
    path.touch(mode=0o600, exist_ok=True)
    path.write_text(json.dumps(evidence, separators=(",", ":")))
