"""Build Rep Scorecard close-rate windows from normalized booking and won evidence."""

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


PACIFIC = ZoneInfo("America/Los_Angeles")
THRESHOLDS = {"target": 15, "watch": 12, "pip": 8}
TRAILING_DAYS = 14
REPLACEMENT_LOOKBACK = timedelta(days=30)
OUTCOMES = {"show", "no_show", "canceled", "rescheduled", "other_booked"}
UNATTRIBUTED_SOURCE = "Unattributed"


def instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Booking and reporting timestamps require a timezone")
    return stamp.astimezone(PACIFIC)


def booking_anchors(rows, cutoff, *, infer_replacements=True):
    """Keep the original appointment and closer for copies and replacements."""
    by_lead = defaultdict(list)
    activity_ids = set()
    for row in rows:
        identity = row["activity_id"]
        if identity in activity_ids:
            raise ValueError(f"Duplicate source activity: {identity}")
        activity_ids.add(identity)
        booked = instant(row["booked_at"])
        if booked < cutoff:
            if row["outcome"] not in OUTCOMES:
                raise ValueError(f"Invalid booking outcome: {identity}")
            lead = row.get("canonical_lead_id") or row["lead_id"]
            starts = instant(row.get("original_starts_at") or row["starts_at"])
            by_lead[lead].append((booked, starts, identity, row))

    for lead, records in by_lead.items():
        # Resolve explicit links before date filtering, including when the
        # replacement falls outside the selected reporting window.
        parents = {identity: identity for _, _, identity, _ in records}

        def root(identity):
            while parents[identity] != identity:
                identity = parents[identity]
            return identity

        calendar = {}
        for _, _, identity, row in sorted(records):
            predecessors = [row.get("replaces_activity_id")]
            predecessors.extend(calendar.setdefault(tuple(key), identity) for key in row.get("calendar_keys", ()))
            for previous in predecessors:
                if previous in parents:
                    parents[root(identity)] = root(previous)

        linked_to = {}
        last = None
        for booked, starts, identity, row in sorted(records):
            component = root(identity)
            anchor = linked_to.get(component)
            if anchor:
                if starts != anchor["starts_at"]:
                    anchor["outcome"] = "rescheduled"
                    if booked > anchor["last_booking"]:
                        anchor["last_booking"] = booked
                        anchor["last_outcome"] = row["outcome"]
                continue
            # A replacement can get a fresh calendar identity. Prefer explicit
            # evidence above and use the preview's bounded fallback otherwise.
            if (infer_replacements and last and last["last_outcome"] in {"canceled", "rescheduled"}
                    and booked - last["last_booking"] <= REPLACEMENT_LOOKBACK):
                linked_to[component] = last
                last["last_booking"] = booked
                last["last_outcome"] = row["outcome"]
                last["outcome"] = "rescheduled"
                continue
            last = {
                "lead_id": lead, "activity_id": identity,
                "rep_id": row.get("original_rep_id") or row.get("rep_id"),
                "starts_at": starts, "booked_at": booked, "last_booking": booked,
                "outcome": row["outcome"], "last_outcome": row["outcome"],
            }
            linked_to[component] = last
        for anchor in {row["activity_id"]: row for row in linked_to.values()}.values():
            yield anchor


def build_windows(source, cutoff, period_start, *, known_through=None):
    cutoff = instant(cutoff if isinstance(cutoff, str) else cutoff.isoformat())
    known_through = instant(known_through) if known_through else cutoff
    if known_through < cutoff:
        raise ValueError("The source cutoff must cover the reporting window")
    last_day = (cutoff - timedelta(microseconds=1)).date()
    if period_start > last_day:
        raise ValueError("The selected period starts after its reporting cutoff")
    trailing_start = last_day - timedelta(days=TRAILING_DAYS - 1)
    anchors = list(booking_anchors(source["bookings"], known_through,
                                   infer_replacements=source.get("infer_replacements", True)))
    rep_ids = tuple(source["roster"])
    wins = {}
    for win in source["wins"]:
        identity = win["opportunity_id"]
        if identity in wins and wins[identity] != win:
            raise ValueError(f"Conflicting won opportunity: {identity}")
        wins[identity] = win
    windows, proof = {}, {}
    for name, start in (("selected", period_start), ("trailing", trailing_start)):
        lead_sources = source.get("lead_sources") if name == "selected" else None
        windows[name], proof[name] = reporting_window(anchors, wins.values(), rep_ids, start, cutoff, lead_sources)
    return {"thresholds": THRESHOLDS, **windows}, proof


def reporting_window(anchors, wins, rep_ids, start, cutoff, lead_sources=None):
    lower = datetime.combine(start, time.min, PACIFIC)
    last_day = (cutoff - timedelta(microseconds=1)).date()
    selected = {}
    for row in sorted(anchors, key=lambda item: (item["booked_at"], item["starts_at"], item["activity_id"])):
        if lower <= row["starts_at"] < cutoff:
            selected.setdefault(row["lead_id"], row)

    def owner(rep):
        return rep if rep in rep_ids else "historical"

    evidence = {rep: {"bookings": {}, "wins": []} for rep in (*rep_ids, "historical", "team")}
    for lead, row in selected.items():
        booking = {"activity_id": row["activity_id"], "outcome": row["outcome"]}
        evidence[owner(row["rep_id"])]["bookings"][lead] = booking
        evidence["team"]["bookings"][lead] = booking
    win_leads = {}
    for row in wins:
        won = row["date_won"]
        if len(won) == 10:
            in_period = start <= date.fromisoformat(won) <= last_day
        else:
            in_period = lower <= instant(won) < cutoff
        if in_period:
            win_leads[row["opportunity_id"]] = row.get("lead_id")
            for rep in (owner(row.get("rep_id")), "team"):
                evidence[rep]["wins"].append(row["opportunity_id"])
    groups = {rep: summarize(group) for rep, group in evidence.items()}
    if lead_sources is not None:
        for rep, group in evidence.items():
            groups[rep]["by_source"] = summarize_sources(group, win_leads, lead_sources)
    return {
        "start": start.isoformat(), "end": last_day.isoformat(), "cutoff": cutoff.isoformat(),
        "groups": groups,
    }, evidence


def summarize_sources(evidence, win_leads, lead_sources):
    bookings = (lead_sources.get(lead) for lead in evidence["bookings"])
    wins = (lead_sources.get(win_leads[win]) for win in evidence["wins"])
    return summarize_source_counts(bookings, wins)


def summarize_source_counts(bookings, wins):
    counts = defaultdict(lambda: {"booked": 0, "wins": 0})
    for source in bookings:
        counts[source or UNATTRIBUTED_SOURCE]["booked"] += 1
    for source in wins:
        counts[source or UNATTRIBUTED_SOURCE]["wins"] += 1
    rows = [{"source": source, **group, "rate": close_rate(**group)} for source, group in counts.items()]
    return sorted(rows, key=lambda row: (-row["booked"], -row["wins"], row["source"]))


def close_rate(booked, wins):
    return round(100 * wins / booked, 2) if booked else None


def summarize(evidence):
    booked = len(evidence["bookings"])
    wins = len(evidence["wins"])
    band = next((name for name, threshold in THRESHOLDS.items() if wins * 100 >= booked * threshold), "below_pip")
    return {
        "booked": booked, "wins": wins,
        "rate": close_rate(booked, wins),
        "band": band if booked else "unavailable",
    }
