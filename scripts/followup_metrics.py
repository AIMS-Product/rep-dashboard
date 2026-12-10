"""Second-call bookings and weekly follow-up capacity at one cutoff."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import re

from adherence_rules import DISQUALIFIED_LEAD_STATUS_ID, LOST_STATUS_ID, WON_STATUS_ID
from shared_periods import PACIFIC, week_start, week_end

WINDOW = timedelta(days=14)
WEEKLY_TARGET = 10
SECOND_CALL_TARGET = 50
UNASSIGNED = "unattributed"
FOLLOW_UP_TYPE = re.compile(r"\bfollow[\s-]*up\b", re.I)
VP_TITLE = re.compile(r"\b(?:vending|vendingpr[eu]+n?[eu]+rs?|vendhub|vp)\b", re.I)
TERMINAL_STATES = {"held", "no_show"}
USED_SLOT_STATES = TERMINAL_STATES | {"planned"}
ARIELLA_FOLLOWUP_TITLE_RULE = "ariella_irvine_vendingpreneurs_follow_up_booked"
CLOSED_WON_LABEL = re.compile(r"(?:^|[^a-z])won(?:[^a-z]|$)", re.I)


def timestamp(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(timezone.utc) if parsed.utcoffset() is not None else None


def identity(name):
    return " ".join(str(name or "").split()).casefold()


def appointment_owner(closer, roster):
    if closer in roster:
        return closer, "assigned_closer"
    return UNASSIGNED, "unverified_assignment"


def prepare_followups(canonical, meetings, dashboard):
    if meetings is None or not canonical.get("close_meeting_outcomes"):
        return None
    # The joint launcher puts the active MTD authority first here.
    from build import NON_BOOKING, calendar_keys, cancellation, preliminary_bucket, preliminary_title_classification

    cutoff = datetime.fromisoformat(canonical["cutoff"]).astimezone(timezone.utc)
    roster = {row["rep_owner_id"]: row["name"] for row in dashboard["reps"]
              if row.get("rep_owner_id") and not row.get("exclude_meetings")}
    outcomes = canonical["close_meeting_outcomes"]
    accepted_first, showed = {}, {}
    for scope in (canonical, *canonical.get("weeks", {}).values(), canonical.get("second_call_scope", {"scheduled_rows": [], "occurred_rows": []})):
        for row in scope["scheduled_rows"]:
            accepted_first[row["meeting_id"]] = row
        for row in scope["occurred_rows"]:
            if row.get("occurred_kind") == "show":
                showed[row["meeting_id"]] = row
    accepted_first.update(showed)

    catalog_by_id = {row["id"]: row for row in meetings.rows}
    first_slots = set()
    first_calendars = defaultdict(set)
    earliest_show_with_calendar = {}
    vp_leads = {row["lead_id"] for row in accepted_first.values()}
    first_calls = defaultdict(list)
    names = {}
    for row in accepted_first.values():
        starts_at = timestamp(row.get("starts_at"))
        if starts_at is None:
            continue
        lead = row["lead_id"]
        first_slots.add((lead, starts_at))
        source = catalog_by_id.get(row["meeting_id"])
        calendars = (
            calendar_keys(source)
            if source and source.get("lead_id") == lead and timestamp(source.get("starts_at")) == starts_at
            else set()
        )
        first_calendars[lead].update(calendars)
        if row.get("occurred_kind") != "show" or starts_at >= cutoff:
            continue
        if calendars:
            earliest_show_with_calendar[lead] = min(earliest_show_with_calendar.get(lead, starts_at), starts_at)
        if row.get("lead_name"):
            names[lead] = row["lead_name"]
        if row.get("lead_status_id") in {DISQUALIFIED_LEAD_STATUS_ID, LOST_STATUS_ID}:
            continue
        # Second-call rate counts qualified shown first calls only, and never
        # closed-won leads, whether or not a second call was booked.
        if not row.get("qualified_show") or closed_won(row):
            continue
        rep, basis = appointment_owner(row.get("appointment_closer"), roster)
        first_calls[row["lead_id"]].append({
            "activity_id": row["meeting_id"], "lead_id": row["lead_id"],
            "lead_name": row.get("lead_name"), "starts_at": starts_at,
            "lead_status_label": row.get("lead_status_label"),
            "rep": rep, "basis": basis, "deadline": starts_at + WINDOW, "second": None,
        })

    # Retained older VP appointments establish the offer context for follow-ups
    # outside the current first-call cohort.
    for row in meetings.rows:
        if ((starts := timestamp(row.get("starts_at"))) and starts < cutoff
                and row.get("user_id") in roster and row.get("lead_id")
                and preliminary_bucket(row) and not cancellation(row, outcomes.get(row.get("outcome_id"), ""))):
            vp_leads.add(row["lead_id"])

    candidates = defaultdict(list)
    for row in meetings.rows:
        lead, title = row.get("lead_id"), row.get("title") or ""
        starts_at = timestamp(row.get("starts_at"))
        created = timestamp(row.get("date_created"))
        updated = timestamp(row.get("date_updated"))
        if (not lead or not starts_at or not created or created >= cutoff or (updated and updated >= cutoff)
                or row["id"] in accepted_first
                or (lead, starts_at) in first_slots or not FOLLOW_UP_TYPE.search(title)
                or NON_BOOKING.search(title)
                or (lead not in vp_leads and not VP_TITLE.search(title))):
            continue
        label = outcomes.get(row.get("outcome_id"), "")
        if cancellation(row, label):
            continue
        calendars = calendar_keys(row)
        bucket, title_rule = preliminary_title_classification(row)
        # This title is also used on genuine first calls. A separate calendar
        # appointment after an accepted show can qualify as a follow-up.
        prior_show = earliest_show_with_calendar.get(lead)
        if bucket and not (
            title_rule == ARIELLA_FOLLOWUP_TITLE_RULE and prior_show and prior_show < starts_at
            and calendars and calendars.isdisjoint(first_calendars[lead])
        ):
            continue
        if starts_at >= cutoff:
            # Close can mark a future appointment completed before it takes place.
            if row.get("status") not in {"upcoming", "completed"}:
                continue
            state = "planned"
        else:
            state = {"completed": "held", "no show": "no_show"}.get(identity(label), "unresolved")
        rep, basis = appointment_owner(row.get("user_id"), roster)
        if rep == UNASSIGNED and lead not in vp_leads:
            continue
        candidates[(lead, starts_at)].append({
            "activity_id": row["id"], "lead_id": lead, "starts_at": starts_at,
            "rep": rep, "basis": basis, "state": state, "calendar": calendars,
            "updated_at": updated or created, "booked_at": created,
        })

    slots = unique_slots(candidates)
    for slot in slots:
        slot["lead_name"] = names.get(slot["lead_id"])
    for episodes in first_calls.values():
        episodes.sort(key=lambda row: (row["starts_at"], row["activity_id"]))
    bookings = sorted((row for row in slots if row["booked_at"]),
                      key=lambda row: (row["booked_at"], row["starts_at"], row["activity_id"]))
    for slot in bookings:
        booked = slot["booked_at"]
        episodes = first_calls.get(slot["lead_id"], ())
        matching = [row for row in episodes if row["starts_at"] < booked <= row["deadline"]]
        if matching and matching[-1]["second"] is None:
            matching[-1]["second"] = slot

    # A terminal lead with no second booking is no longer a follow-up opportunity.
    # Retain booked episodes (other than closed won, removed above); their
    # success still belongs in the historical rate.
    def closed_unbooked(row):
        label = str(row.get("lead_status_label") or "")
        return row["second"] is None and bool(re.search(
            r"(?:^|[^a-z])(?:closed|lost|won|dq|disqualif[a-z]*)(?:[^a-z]|$)", label, re.I
        ))

    return cutoff, roster, [row for episodes in first_calls.values() for row in episodes
                            if not closed_unbooked(row)], slots


def closed_won(row):
    return (row.get("lead_status_id") == WON_STATUS_ID
            or bool(CLOSED_WON_LABEL.search(str(row.get("lead_status_label") or ""))))


def unique_slots(candidates):
    latest_calendar = {}
    calendar_bookings = {}
    for items in candidates.values():
        for row in items:
            for calendar in row["calendar"]:
                key = (row["lead_id"], calendar)
                latest_calendar[key] = max(latest_calendar.get(key, row["starts_at"]), row["starts_at"])
                if (booked := row["booked_at"]) <= row["starts_at"]:
                    calendar_bookings[key] = min(calendar_bookings.get(key, booked), booked)

    slots = []
    for items in candidates.values():
        terminal = [r for r in items if r["state"] in TERMINAL_STATES]
        rows = terminal or [
            row for row in items if all(latest_calendar[(row["lead_id"], key)] == row["starts_at"]
                                        for key in row["calendar"])
        ]
        if not rows:
            continue
        selected = max(rows, key=lambda row: (row["updated_at"], row["activity_id"])).copy()
        bookings = [row["booked_at"] for row in items if row["booked_at"] <= row["starts_at"]]
        bookings.extend(calendar_bookings[key] for row in rows for calendar in row["calendar"]
                        if (key := (row["lead_id"], calendar)) in calendar_bookings)
        selected["booked_at"] = min(bookings) if bookings else None
        if len({row["state"] for row in rows}) > 1:
            selected.update(state="unresolved", rep=UNASSIGNED, basis="conflicting_outcomes")
        elif len({row["rep"] for row in rows if row["rep"] != UNASSIGNED}) > 1:
            selected.update(rep=UNASSIGNED, basis="conflicting_attribution")
        elif selected["rep"] == UNASSIGNED:
            proven = [row for row in rows if row["rep"] != UNASSIGNED]
            if proven:
                best = max(proven, key=lambda row: (row["updated_at"], row["activity_id"]))
                selected.update(rep=best["rep"], basis=best["basis"])
        slots.append(selected)
    return sorted(slots, key=lambda row: (row["starts_at"], row["activity_id"]))


def detail(row, roster):
    return {
        "activity_id": row["activity_id"], "lead_id": row["lead_id"], "lead_name": row.get("lead_name"),
        "starts_at": row["starts_at"].isoformat(), "rep": roster.get(row["rep"]),
        "rep_id": row["rep"] if row["rep"] in roster else None, "basis": row["basis"],
    }


def summary(cohort, slots, cutoff):
    booked = sum(row["second"] is not None for row in cohort)
    showed = len(cohort)
    return {
        "second_call": {
            "rate": round(booked * 100 / showed, 1) if showed else None,
            "booked": booked, "showed": showed,
            "pending": sum(row["second"] is None and cutoff <= row["deadline"] for row in cohort),
            "target": SECOND_CALL_TARGET,
            "unattributed": sum(row["rep"] == UNASSIGNED for row in cohort),
        },
        "slots": {
            "used": sum(row["state"] in USED_SLOT_STATES for row in slots),
            "held": sum(row["state"] == "held" for row in slots),
            "no_show": sum(row["state"] == "no_show" for row in slots),
            "planned": sum(row["state"] == "planned" for row in slots),
            "unresolved": sum(row["state"] == "unresolved" for row in slots),
            "unattributed": sum(row["rep"] == UNASSIGNED and row["state"] in USED_SLOT_STATES for row in slots),
        },
    }


def attach_followup_metrics(dashboard, prepared, start, end, *, period_key, week, trailing_second_call=False):
    if prepared is None:
        return None
    cutoff, roster, first_calls, all_slots = prepared
    second_start = ((cutoff - timedelta(microseconds=1)).astimezone(PACIFIC).date() - timedelta(days=13))
    second_lower = datetime.combine(second_start, datetime.min.time(), PACIFIC) if trailing_second_call else start
    second_end = cutoff if trailing_second_call else end
    cohort = [row for row in first_calls if second_lower <= row["starts_at"] < second_end]
    week_end_date = week_end(week)
    slots = [row for row in all_slots if start <= row["starts_at"] < end]
    last_day = (end.astimezone(PACIFIC) - timedelta(microseconds=1)).date()
    first_day = start.astimezone(PACIFIC).date()
    rows_by_rep = {rep: ([r for r in cohort if r["rep"] == rep], [r for r in slots if r["rep"] == rep])
                   for rep in roster}
    rows_by_rep["team"] = (cohort, slots)
    public = {rep: summary(episodes, appointments, cutoff)
              for rep, (episodes, appointments) in rows_by_rep.items()}
    for rep, scores in public.items():
        weekly_target = WEEKLY_TARGET * len(roster) if rep == "team" else WEEKLY_TARGET
        scores["slots"].update(target=weekly_target if period_key != "month" else None)
    dashboard["sales_followup"] = {
        "version": 5 if trailing_second_call else 4, "period": period_key, "cutoff": cutoff.isoformat(),
        **({"second_start": second_start.isoformat(), "second_end": (cutoff - timedelta(microseconds=1)).astimezone(PACIFIC).date().isoformat(),
            "second_start_at": second_lower.isoformat()} if trailing_second_call else {}),
        "slot_start": first_day.isoformat(), "slot_end": last_day.isoformat(),
        "slot_start_at": start.isoformat(), "slot_end_exclusive": end.isoformat(),
        "slot_weekly_target_per_rep": WEEKLY_TARGET,
        "slot_week": week.isoformat(), "slot_week_end": (week_end_date - timedelta(days=1)).isoformat(),
        "team": public["team"],
    }
    private = {}
    for rep, (episodes, appointments) in rows_by_rep.items():
        private[rep] = {
            "second_call": [
                {**detail(row, roster), "deadline": row["deadline"].isoformat(),
                 "lead_status_label": row.get("lead_status_label"),
                 "pending": row["second"] is None and row["deadline"] >= cutoff,
                 "second": {**detail(row["second"], roster), "booked_at": row["second"]["booked_at"].isoformat()}
                           if row["second"] else None}
                for row in sorted(episodes, key=lambda row: (row["starts_at"], row["activity_id"]))
            ],
            "slots": [{**detail(row, roster), "state": row["state"]} for row in appointments],
        }
    if period_key == "month":
        weeks = []
        key = week_start(first_day)
        while key <= last_day:
            weeks.append(key)
            key = week_end(key)
        dashboard["sales_followup"]["slot_weeks"] = [
            {"start": max(key, first_day).isoformat(),
             "end": min(week_end(key) - timedelta(days=1), last_day).isoformat()}
            for key in weeks
        ]
        for rep in rows_by_rep:
            public[rep]["weekly_used"] = slots_by_week(private[rep]["slots"], weeks)
    for row in dashboard["reps"]:
        if row.get("rep_owner_id") in public:
            row["sales_followup"] = public[row["rep_owner_id"]]
    return private


def slots_by_week(slots, weeks):
    used = {key: 0 for key in weeks}
    for row in slots:
        key = week_start(timestamp(row["starts_at"]).astimezone(PACIFIC).date())
        if row["state"] in USED_SLOT_STATES:
            used[key] += 1
    return list(used.values())


def attach_untagged_meetings(dashboard, details, rows, start, end):
    team = [{**row, "rep_id": row["owner_id"]} for row in rows
            if start <= timestamp(row["starts_at"]) < end]
    for owner, evidence in details.items():
        evidence["untagged"] = team if owner == "team" else [row for row in team if row["rep_id"] == owner]
    dashboard["untagged_meetings"] = summarize_untagged_meetings(team, details)


def summarize_untagged_meetings(team, owners):
    by_day = defaultdict(Counter)
    totals = {owner: 0 for owner in owners}
    for row in team:
        owner = row["rep_id"]
        day = timestamp(row["starts_at"]).astimezone(PACIFIC).date().isoformat()
        by_day[day][owner] += 1
        totals[owner] += 1
        totals["team"] += 1
    return {"totals": totals, "days": dict(sorted(by_day.items(), reverse=True))}


def scorecard_second_call_leads(period, *, version=3):
    """Project the lead status and relevant timing from verified appointment rows."""
    scopes = {}
    for owner, evidence in period.items():
        groups = {"booked": [], "open": [], "expired": []}
        for row in evidence["second_call"]:
            lead_id = row["lead_id"]
            if not re.fullmatch(r"lead_[A-Za-z0-9]+", lead_id or ""):
                raise ValueError("Second-call lead has no valid Close record")
            state = "booked" if row["second"] else "open" if row["pending"] else "expired"
            lead = {
                "name": row["lead_name"] or "Close lead",
                "url": f"https://app.close.com/lead/{lead_id}/",
            }
            if version >= 2 and state == "booked":
                lead["booked_at"] = row["second"]["booked_at"]
            if version >= 2 and state == "open":
                lead["deadline"] = row["deadline"]
            if version >= 3 and row.get("lead_status_label"):
                lead["lead_status"] = row["lead_status_label"]
            groups[state].append(lead)
        for rows in groups.values():
            rows.sort(key=lambda row: (row["name"].casefold(), row["url"]))
        scopes[owner] = groups
    return scopes


def verify_followup_evidence(dashboard, evidence):
    """Reconcile independently from the exact rows served by the private drawer."""
    views = (dashboard, *dashboard.get("weeks", {}).values())
    if set(evidence) != {view["sales_followup"]["period"] for view in views}:
        raise ValueError("Follow-up evidence is missing a reporting period")
    for view in views:
        header = view["sales_followup"]
        period_rows = evidence[header["period"]]
        if "second_call_leads" in header:
            version = header.get("second_call_leads_version", 1)
            if version not in (1, 2, 3):
                raise ValueError("Unsupported second-call lead list version")
            if header["second_call_leads"] != scorecard_second_call_leads(period_rows, version=version):
                raise ValueError("Published second-call lead lists differ from appointment evidence")
        reps = {row["rep_owner_id"]: row for row in view["reps"] if "sales_followup" in row}
        public = {"team": header["team"], **{rep: row["sales_followup"] for rep, row in reps.items()}}
        if public.keys() != period_rows.keys():
            raise ValueError("Follow-up evidence roster differs from the scorecard")
        for rep, rows in period_rows.items():
            first, slots = rows["second_call"], rows["slots"]
            cutoff = timestamp(header["cutoff"])
            for row in first:
                if header["version"] >= 5 and not timestamp(header["second_start_at"]) <= timestamp(row["starts_at"]) < cutoff:
                    raise ValueError("First call lies outside the trailing 14-day window")
                if row["second"]:
                    booked_at = timestamp(row["second"]["booked_at"])
                    if not timestamp(row["starts_at"]) < booked_at <= timestamp(row["deadline"]) or booked_at >= cutoff:
                        raise ValueError("Second-call booking lies outside the verified booking window")
                pending = not row["second"] and timestamp(row["deadline"]) >= cutoff
                if row["pending"] != pending:
                    raise ValueError("Second-call booking has an inconsistent open window")
            booked = sum(row["second"] is not None for row in first)
            first_counts = {
                "rate": round(100 * booked / len(first), 1) if first else None,
                "booked": booked, "showed": len(first),
                "pending": sum(row["pending"] for row in first), "target": SECOND_CALL_TARGET,
                "unattributed": sum(row["rep"] is None for row in first),
            }
            if header["version"] >= 2:
                bounds = timestamp(header["slot_start_at"]), timestamp(header["slot_end_exclusive"])
                if any(not bounds[0] <= timestamp(row["starts_at"]) < bounds[1] for row in slots):
                    raise ValueError("Follow-up slot lies outside the selected reporting window")
            weekly_target = WEEKLY_TARGET * len(reps) if rep == "team" else WEEKLY_TARGET
            slot_counts = {
                "used": sum(row["state"] in USED_SLOT_STATES for row in slots),
                **{state: sum(row["state"] == state for row in slots)
                   for state in ("held", "no_show", "planned", "unresolved")},
                "unattributed": sum(row["rep"] is None and row["state"] in USED_SLOT_STATES for row in slots),
                "target": None if header["version"] >= 2 and header["period"] == "month" else weekly_target,
            }
            expected = {"second_call": first_counts, "slots": slot_counts}
            if "slot_weeks" in header:
                weeks = [week_start(datetime.fromisoformat(week["start"]).date()) for week in header["slot_weeks"]]
                expected["weekly_used"] = slots_by_week(rows.get("earlier_slots", []) + slots, weeks)
            if public[rep] != expected:
                raise ValueError("Follow-up drawer counts differ from the scorecard")
        if "untagged_meetings" in view:
            untagged = period_rows["team"]["untagged"]
            if any(not bounds[0] <= timestamp(row["starts_at"]) < min(bounds[1], cutoff)
                   or row["rep_id"] not in reps for row in untagged):
                raise ValueError("Untagged meeting lies outside the verified date range or roster")
            if view["untagged_meetings"] != summarize_untagged_meetings(untagged, period_rows):
                raise ValueError("Untagged meeting counts differ from appointment evidence")
        for metric in period_rows["team"].keys() - {"first_calls"}:
            team = period_rows["team"][metric]
            if len({row["activity_id"] for row in team}) != len(team):
                raise ValueError("Duplicate activity in the team follow-up drawer")
            for rep in reps:
                if period_rows[rep][metric] != [detail for detail in team if detail["rep_id"] == rep]:
                    raise ValueError("Individual follow-up drawer differs from the corresponding team rows")
