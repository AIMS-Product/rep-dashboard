from copy import deepcopy
from datetime import datetime
import unittest

from adherence_rules import DISQUALIFIED_LEAD_STATUS_ID, LOST_STATUS_ID
from followup_metrics import attach_followup_metrics, prepare_followups, scorecard_second_call_leads, verify_followup_evidence
from shared_close_meetings import SharedCloseMeetings
from shared_periods import week_start

CUTOFF = "2026-11-24T10:00:00-08:00"
ALICE = "user_A"
BOB = "user_B"
REPS = [{"name": "Alice Rep", "rep_owner_id": ALICE}, {"name": "Bob Rep", "rep_owner_id": BOB}]
OUTCOMES = {"held": "Completed", "miss": "No Show", "empty": ""}
ARIELLA_TITLE = "Vendingpreneurs Follow-Up with Ariella"


def meeting(name, day, *, lead, rep=ALICE, title="VP Follow-up", outcome="held",
            status="completed", event=None, hour="09:00:00"):
    offset = "-07:00" if day <= 1 else "-08:00"
    at = f"2026-11-{day:02d}T{hour}{offset}"
    row = {"id": f"acti_{name}", "lead_id": f"lead_{lead}", "user_id": rep, "title": title,
           "starts_at": at, "date_created": "2026-10-20T12:00:00Z",
           "date_updated": "2026-10-21T12:00:00Z", "status": status, "outcome_id": outcome}
    if event:
        row.update(provider_calendar_type="google", provider_calendar_event_id=event)
    return row


def first(row):
    return {"meeting_id": row["id"], "lead_id": row["lead_id"], "starts_at": row["starts_at"],
            "appointment_closer": row["user_id"],
            "lead_name": "Demo contact " + row["lead_id"].removeprefix("lead_"), "occurred_kind": "show", "qualified_show": True}


def shared_example():
    a1 = meeting("firstA", 2, lead="one", title="Vendingpreneurs Next Steps Call")
    a2 = meeting("firstB", 3, lead="two", rep=BOB, title="Vendingpreneurs Next Steps Call")
    a3 = meeting("firstC", 20, lead="three", title="Vendingpreneurs Next Steps Call", event="three-first")
    a4 = meeting("firstD", 4, lead="four", rep=None, title="Vendingpreneurs Next Steps Call")
    a5 = meeting("firstE", 5, lead="five", title="Vendingpreneurs Next Steps Call")
    a6 = meeting("firstF", 9, lead="six", rep=BOB, title="Vendingpreneurs Next Steps Call")
    rows = [a1, a2, a3, a4, a5, a6,
            meeting("exact14", 16, lead="one", rep=BOB, event="same"),
            meeting("duplicate", 16, lead="one", rep=BOB, event="same"),
            meeting("third", 23, lead="one", rep=BOB),
            meeting("late", 17, lead="two", hour="09:00:01"),
            meeting("early", 23, lead="three", rep=BOB, title=ARIELLA_TITLE, event="three-followup"),
            meeting("unknownRep", 23, lead="four", rep=None, hour="12:00:00"),
            meeting("usedMiss", 23, lead="one", rep=ALICE, outcome="miss", hour="11:00:00"),
            meeting("planned", 25, lead="two", rep=BOB, outcome="empty", status="upcoming", event="moved"),
            meeting("superseded", 23, lead="two", outcome="empty", event="moved", hour="10:00:00"),
            meeting("void", 24, lead="two", outcome="miss", status="declined-by-lead"),
            meeting("internal", 24, lead="two", title="Enrollment Follow-up"),
            meeting("nextFirst", 24, lead="two", title="Vendingpreneurs Next Steps Call"),
            meeting("pendingStatus", 24, lead="two", outcome="empty"),
            meeting("lateHeld", 24, lead="five", rep=ALICE, hour="08:00:00"),
            meeting("nextWeek", 27, lead="two", outcome="empty", status="upcoming", event="following"),
            meeting("cancelPlanned", 25, lead="five", outcome="empty", status="canceled")]
    bookings = {
        "acti_exact14": "2026-11-16T09:00:00-08:00",
        "acti_duplicate": "2026-11-16T09:00:00-08:00",
        "acti_late": "2026-11-17T09:00:01-08:00",
        "acti_early": "2026-11-21T09:00:00-08:00",
        "acti_planned": "2026-11-10T09:00:00-08:00",
        "acti_superseded": "2026-11-10T09:00:00-08:00",
    }
    for row in rows:
        if row["id"] in bookings:
            row["date_updated"] = row["date_created"] = bookings[row["id"]]
    firsts = [first(row) for row in (a1, a2, a3, a4, a5, a6)]
    data = {"cutoff": CUTOFF, "scheduled_rows": firsts, "occurred_rows": firsts,
            "close_meeting_outcomes": OUTCOMES}
    return data, SharedCloseMeetings(rows)


class FollowupMetricsTests(unittest.TestCase):
    def report(self):
        data, meetings = shared_example()
        dashboard = {"reps": deepcopy(REPS)}
        prepared = prepare_followups(data, meetings, dashboard)
        cutoff = datetime.fromisoformat(CUTOFF)
        details = attach_followup_metrics(
            dashboard, prepared, datetime.fromisoformat("2026-11-01T00:00:00-07:00"), cutoff,
            period_key="month", week=week_start(cutoff.date()))
        verify_followup_evidence(dashboard, {"month": details})
        return dashboard, details, prepared

    def test_booking_rate_uses_all_showed_calls_and_credits_the_first_call_rep(self):
        board, details, _ = self.report()
        alice, bob = [row["sales_followup"]["second_call"] for row in board["reps"]]
        team = board["sales_followup"]["team"]["second_call"]
        self.assertEqual((alice["booked"], alice["showed"], alice["rate"], alice["pending"]), (2, 3, 66.7, 0))
        self.assertEqual((bob["booked"], bob["showed"], bob["rate"]), (1, 2, 50))
        self.assertEqual((team["booked"], team["showed"], team["rate"], team["pending"]), (3, 6, 50, 0))
        self.assertEqual(team["unattributed"], 1)
        first_call = next(row for row in details[ALICE]["second_call"] if row["activity_id"] == "acti_firstA")
        self.assertEqual(first_call["second"]["rep"], "Bob Rep")
        self.assertEqual(first_call["second"]["booked_at"], first_call["deadline"])
        later = next(row for row in details[BOB]["second_call"] if row["activity_id"] == "acti_firstB")
        self.assertEqual(later["second"]["activity_id"], "acti_planned")
        self.assertGreater(later["second"]["starts_at"], later["deadline"])
        self.assertLess(later["second"]["booked_at"], later["deadline"])

    def test_disqualification_removes_rate_and_drilldown_rows_but_preserves_slots(self):
        data, meetings = shared_example()
        dashboard = {"reps": deepcopy(REPS)}
        _, _, previous, original_slots = prepare_followups(data, meetings, dashboard)
        excluded = {row["lead_id"] for row in previous if row["activity_id"] in {"acti_firstA", "acti_firstF"}}
        self.assertTrue(any(row["lead_id"] in excluded and row["second"] for row in previous))
        for row in data["occurred_rows"]:
            if row["lead_id"] in excluded:
                row["lead_status_id"] = DISQUALIFIED_LEAD_STATUS_ID

        prepared = prepare_followups(data, meetings, dashboard)
        cutoff = datetime.fromisoformat(CUTOFF)
        details = attach_followup_metrics(dashboard, prepared,
            datetime.fromisoformat("2026-11-01T00:00:00-07:00"), cutoff, period_key="month", week=week_start(cutoff.date()))
        verify_followup_evidence(dashboard, {"month": details})
        self.assertEqual(prepared[3], original_slots)
        links = [lead["url"] for rows in scorecard_second_call_leads(details)["team"].values() for lead in rows]
        self.assertTrue(all(f"https://app.close.com/lead/{lead}/" not in links for lead in excluded))
        self.assertEqual({row["lead_id"] for row in details["team"]["second_call"]},
                         {row["lead_id"] for row in previous} - excluded)
        scores = dashboard["sales_followup"]["team"]["second_call"]
        remaining = [row for row in previous if row["lead_id"] not in excluded]
        self.assertEqual((scores["booked"], scores["showed"]), (sum(bool(row["second"]) for row in remaining), len(remaining)))

    def test_lost_leads_are_excluded_from_every_second_call_group(self):
        data, meetings = shared_example()
        open_call = first(meeting("open", 20, lead="open", title="Vendingpreneurs Next Steps Call"))
        data["occurred_rows"].append(open_call)
        dashboard = {"reps": deepcopy(REPS)}
        cutoff = datetime.fromisoformat(CUTOFF)
        start = datetime.fromisoformat("2026-11-01T00:00:00-07:00")
        scopes = {"period_key": "month", "week": week_start(cutoff.date())}

        original = prepare_followups(data, meetings, dashboard)
        previous = attach_followup_metrics(dashboard, original, start, cutoff, **scopes)
        previous_groups = scorecard_second_call_leads(previous)
        lost_by_group = {"booked": "lead_one", "open": "lead_open", "expired": "lead_six"}
        for group, lead_id in lost_by_group.items():
            url = f"https://app.close.com/lead/{lead_id}/"
            self.assertTrue(any(lead["url"] == url for lead in previous_groups["team"][group]))
        for row in data["occurred_rows"]:
            if row["lead_id"] in lost_by_group.values():
                row.update(lead_status_id=LOST_STATUS_ID, lead_status_label="💔 Lost")

        prepared = prepare_followups(data, meetings, dashboard)
        details = attach_followup_metrics(dashboard, prepared, start, cutoff, **scopes)
        groups = scorecard_second_call_leads(details)
        dashboard["sales_followup"].update(second_call_leads=groups, second_call_leads_version=3)
        verify_followup_evidence(dashboard, {"month": details})
        self.assertEqual(prepared[3], original[3])
        self.assertEqual(set(groups), set(previous_groups))
        for owner, old_groups in previous_groups.items():
            for group, lead_id in lost_by_group.items():
                url = f"https://app.close.com/lead/{lead_id}/"
                self.assertEqual(groups[owner][group], [lead for lead in old_groups[group] if lead["url"] != url])
        scores = dashboard["sales_followup"]["team"]["second_call"]
        self.assertEqual((scores["booked"], scores["showed"], scores["pending"], scores["rate"]), (2, 4, 0, 50))

    def test_published_lists_show_actual_booking_time_and_preserve_older_lists(self):
        board, details, _ = self.report()
        scope = board["sales_followup"]
        scope["second_call_leads"] = scorecard_second_call_leads(details, version=1)
        verify_followup_evidence(board, {"month": details})
        published = scorecard_second_call_leads(details, version=2)
        scope.update(second_call_leads_version=2, second_call_leads=published)
        verify_followup_evidence(board, {"month": details})
        later = next(row for row in details[BOB]["second_call"] if row["activity_id"] == "acti_firstB")
        self.assertIn({"name": "Demo contact two", "url": "https://app.close.com/lead/lead_two/",
                       "booked_at": later["second"]["booked_at"]}, published[BOB]["booked"])
        for groups in published.values():
            self.assertTrue(all(set(row) == {"name", "url"} for row in groups["expired"]))
        published[BOB]["booked"][0]["booked_at"] = later["second"]["starts_at"]
        with self.assertRaisesRegex(ValueError, "lead lists differ"):
            verify_followup_evidence(board, {"month": details})

    def test_published_status_comes_from_the_scored_lead_and_covers_all_groups(self):
        shown = first(meeting("showed", 20, lead="open", title="Vendingpreneurs Next Steps Call"))
        shown["lead_status_label"] = "Qualified"
        data, meetings = shared_example()
        for row in data["occurred_rows"]:
            row["lead_status_label"] = "In pipeline"
        for rows in (data["scheduled_rows"], data["occurred_rows"]):
            rows.append(shown)
        board = {"reps": deepcopy(REPS)}
        cutoff = datetime.fromisoformat(CUTOFF)
        details = attach_followup_metrics(
            board, prepare_followups(data, meetings, board),
            datetime.fromisoformat("2026-11-01T00:00:00-07:00"), cutoff,
            period_key="month", week=week_start(cutoff.date()),
        )
        projected = scorecard_second_call_leads(details)
        board["sales_followup"].update(second_call_leads=projected, second_call_leads_version=3)
        verify_followup_evidence(board, {"month": details})
        for group, label in (("booked", "In pipeline"), ("open", "Qualified"), ("expired", "In pipeline")):
            self.assertTrue(projected["team"][group])
            self.assertTrue(all(row["lead_status"] == label for row in projected["team"][group]))
        projected["team"]["open"][0]["lead_status"] = "Incorrect status"
        with self.assertRaisesRegex(ValueError, "lead lists differ"):
            verify_followup_evidence(board, {"month": details})

    def test_open_window_is_visible_before_booking_and_resolves_at_the_booking_cutoff(self):
        shown = first(meeting("showed", 20, lead="new", title="Vendingpreneurs Next Steps Call"))
        second = meeting("second", 30, lead="new", outcome="empty", status="upcoming")
        second["date_created"] = second["date_updated"] = "2026-11-22T09:00:00-08:00"
        for end, expected in [("2026-11-22T09:00:00-08:00", (0, 1)), (CUTOFF, (1, 0))]:
            source = {"cutoff": end, "scheduled_rows": [shown], "occurred_rows": [shown],
                      "close_meeting_outcomes": OUTCOMES}
            board = {"reps": deepcopy(REPS)}
            prepared = prepare_followups(source, SharedCloseMeetings([second]), board)
            cutoff = datetime.fromisoformat(end)
            details = attach_followup_metrics(
                board, prepared, datetime.fromisoformat("2026-11-01T00:00:00-07:00"),
                cutoff, period_key="month", week=week_start(cutoff.date()),
            )
            verify_followup_evidence(board, {"month": details})
            result = board["sales_followup"]["team"]["second_call"]
            self.assertEqual((result["booked"], result["pending"]), expected)
            published = scorecard_second_call_leads(details)["team"]
            if result["pending"]:
                self.assertEqual(published["open"][0]["deadline"], details["team"]["second_call"][0]["deadline"])
                self.assertEqual(set(published["open"][0]), {"name", "url", "deadline"})
            else:
                self.assertEqual(published["booked"][0]["booked_at"], details["team"]["second_call"][0]["second"]["booked_at"])

    def test_future_completed_followups_count_as_booked_unless_canceled(self):
        shown = first(meeting("showed", 20, lead="new", title="Vendingpreneurs Next Steps Call"))
        booked_at = "2026-11-20T09:47:00-08:00"
        cutoff = datetime.fromisoformat(CUTOFF)
        for status, outcome, group in (
            ("completed", "empty", "booked"),
            ("completed", "held", "booked"),
            ("canceled", "empty", "open"),
            ("completed", "canceled", "open"),
        ):
            with self.subTest(status=status, outcome=outcome):
                followup = meeting("second", 30, lead="new", outcome=outcome, status=status)
                followup.update(date_created=booked_at, date_updated=booked_at)
                source = {
                    "cutoff": CUTOFF, "scheduled_rows": [shown], "occurred_rows": [shown],
                    "close_meeting_outcomes": {**OUTCOMES, "canceled": "Canceled"},
                }
                board = {"reps": deepcopy(REPS)}
                prepared = prepare_followups(source, SharedCloseMeetings([followup]), board)
                details = attach_followup_metrics(
                    board, prepared, datetime.fromisoformat("2026-11-01T00:00:00-07:00"), cutoff,
                    period_key="month", week=week_start(cutoff.date()),
                )
                published = scorecard_second_call_leads(details)[ALICE]
                self.assertEqual([row["name"] for row in published[group]], ["Demo contact new"])
                other_group = "open" if group == "booked" else "booked"
                self.assertFalse(published[other_group])
                if group == "booked":
                    self.assertEqual(published[group][0]["booked_at"], "2026-11-20T17:47:00+00:00")
                    self.assertEqual([slot["state"] for slot in prepared[3]], ["planned"])
                else:
                    self.assertFalse(prepared[3])

    def test_monthly_slots_use_the_full_elapsed_period_and_listed_rep(self):
        board, details, _ = self.report()
        alice, bob = [row["sales_followup"]["slots"] for row in board["reps"]]
        team = board["sales_followup"]["team"]["slots"]
        self.assertEqual((alice["used"], alice["no_show"], alice["planned"], alice["target"]), (3, 1, 0, None))
        self.assertEqual((bob["used"], bob["planned"], bob["target"]), (3, 0, None))
        self.assertEqual((team["used"], team["held"], team["no_show"], team["planned"],
                          team["unresolved"], team["unattributed"], team["target"]), (7, 6, 1, 0, 1, 1, None))
        slots = {r["activity_id"]: r for r in details["team"]["slots"]}
        self.assertEqual(slots["acti_lateHeld"]["basis"], "assigned_closer")
        self.assertIsNone(slots["acti_unknownRep"]["rep"])
        self.assertNotIn("acti_nextFirst", slots)
        self.assertNotIn("acti_superseded", slots)
        self.assertNotIn("acti_planned", slots)
        self.assertNotIn("acti_nextWeek", slots)
        self.assertEqual(sum(board["sales_followup"]["team"]["weekly_used"]), team["used"])
        self.assertNotIn("acti_cancelPlanned", slots)
        self.assertNotIn("acti_internal", slots)
        self.assertNotIn("acti_void", slots)

    def test_newly_elapsed_slot_is_counted_once_when_held(self):
        before, _, _ = self.report()
        data, meetings = shared_example()
        after_cutoff = datetime.fromisoformat("2026-11-26T10:00:00-08:00")
        data["cutoff"] = after_cutoff.isoformat()
        booking = next(row for row in meetings.rows if row["id"] == "acti_planned")
        booking.update(status="completed", outcome_id="held")
        after = {"reps": deepcopy(REPS)}
        prepared = prepare_followups(data, meetings, after)
        details = attach_followup_metrics(after, prepared, datetime.fromisoformat("2026-11-01T00:00:00-07:00"),
                                          after_cutoff, period_key="month", week=week_start(after_cutoff.date()))
        verify_followup_evidence(after, {"month": details})
        before_slots = before["sales_followup"]["team"]["slots"]
        after_slots = after["sales_followup"]["team"]["slots"]
        self.assertEqual(after_slots["used"], before_slots["used"] + 1)
        self.assertEqual(after_slots["planned"], 0)
        self.assertEqual(after_slots["held"], before_slots["held"] + 1)
        self.assertEqual(after["sales_followup"]["team"]["weekly_used"][-1],
                         before["sales_followup"]["team"]["weekly_used"][-1] + 1)
        self.assertEqual([r["state"] for r in details[BOB]["slots"] if r["activity_id"] == booking["id"]],
                         ["held"])

    def test_weekly_view_changes_cohort_and_slots_together(self):
        board, _, prepared = self.report()
        weekly = {"reps": deepcopy(REPS)}
        details = attach_followup_metrics(
            weekly, prepared, datetime.fromisoformat("2026-11-16T00:00:00-08:00"),
            datetime.fromisoformat("2026-11-23T00:00:00-08:00"),
            period_key="2026-11-16", week=datetime.fromisoformat("2026-11-16").date())
        self.assertEqual(weekly["sales_followup"]["team"]["second_call"]["showed"], 1)
        self.assertEqual(weekly["sales_followup"]["team"]["second_call"]["rate"], 100)
        self.assertEqual(details["team"]["second_call"][0]["second"]["activity_id"], "acti_early")
        ids = {row["activity_id"] for row in details["team"]["slots"]}
        self.assertEqual(len(ids & {"acti_duplicate", "acti_exact14"}), 1)
        self.assertEqual(weekly["sales_followup"]["team"]["slots"]["used"], 2)
        self.assertEqual(weekly["sales_followup"]["team"]["slots"]["target"], 20)
        self.assertEqual((weekly["sales_followup"]["slot_start"], weekly["sales_followup"]["slot_end"]),
                         ("2026-11-16", "2026-11-22"))

    def test_earlier_view_keeps_show_evidence_when_later_scope_lists_the_same_booking(self):
        data, meetings = shared_example()
        original = data["occurred_rows"][0]
        data["weeks"] = {"week": {"scheduled_rows": [
            {key: value for key, value in original.items() if key != "occurred_kind"}
        ], "occurred_rows": []}}
        prepared = prepare_followups(data, meetings, {"reps": REPS})
        self.assertTrue(any(row["activity_id"] == "acti_firstA" for row in prepared[2]))

    def test_first_call_reuses_scorecards_accepted_closer(self):
        data, meetings = shared_example()
        # The reporting authority has already resolved this appointment's closer.
        data["occurred_rows"][0]["appointment_closer"] = BOB
        prepared = prepare_followups(data, meetings, {"reps": REPS})
        episode = next(row for row in prepared[2] if row["activity_id"] == "acti_firstA")
        self.assertEqual(episode["rep"], BOB)

    def test_overlapping_title_requires_a_distinct_appointment_after_an_accepted_show(self):
        first_meeting = meeting("shown", 2, lead="one", title="Vendingpreneurs Next Steps Call", event="first")
        prior_no_show = meeting("missed", 3, lead="two", title="Vendingpreneurs Next Steps Call",
                              event="missed-first", outcome="miss")
        missed = {**first(prior_no_show), "occurred_kind": "no_show"}
        another_first = meeting("accepted", 4, lead="three", title=ARIELLA_TITLE, event="accepted-first")
        firsts = [first(first_meeting), missed, first(another_first)]
        data = {"cutoff": CUTOFF, "scheduled_rows": firsts, "occurred_rows": firsts,
                "close_meeting_outcomes": OUTCOMES}
        rows = [first_meeting, prior_no_show, another_first,
                meeting("sameCalendar", 6, lead="one", title=ARIELLA_TITLE, event="first"),
                meeting("sameTime", 2, lead="one", title=ARIELLA_TITLE, event="copy"),
                meeting("beforeShow", 1, lead="one", title=ARIELLA_TITLE, event="before"),
                meeting("noCalendar", 8, lead="one", title=ARIELLA_TITLE),
                meeting("canceled", 9, lead="one", title=ARIELLA_TITLE, event="canceled", status="canceled"),
                meeting("afterNoShow", 8, lead="two", title=ARIELLA_TITLE, event="later-two"),
                meeting("inWindow", 10, lead="one", title=ARIELLA_TITLE, event="in-window", rep=BOB),
                meeting("outsideWindow", 23, lead="one", title=ARIELLA_TITLE, event="outside-window")]
        board = {"reps": deepcopy(REPS)}
        booked = next(row for row in rows if row["id"] == "acti_inWindow")
        booked["date_created"] = booked["date_updated"] = "2026-11-03T09:00:00-08:00"
        prepared = prepare_followups(data, SharedCloseMeetings(rows), board)
        slots = {row["activity_id"] for row in prepared[3]}
        self.assertEqual(slots, {"acti_inWindow", "acti_outsideWindow"})
        start = datetime.fromisoformat("2026-11-01T00:00:00-07:00")
        cutoff = datetime.fromisoformat(CUTOFF)
        details = attach_followup_metrics(
            board, prepared, start, cutoff, period_key="month", week=week_start(cutoff.date()))
        verify_followup_evidence(board, {"month": details})
        episode = next(row for row in details[ALICE]["second_call"] if row["activity_id"] == "acti_shown")
        self.assertEqual(episode["second"]["activity_id"], "acti_inWindow")
        self.assertEqual(episode["second"]["rep_id"], BOB)
        self.assertEqual(details[ALICE]["slots"][0]["activity_id"], "acti_outsideWindow")

    def test_followup_title_requires_follow_up_words(self):
        prior = meeting("prior", 11, lead="one", title="Vendingpreneurs Next Steps Call")
        accepted = first(prior)
        data = {"cutoff": CUTOFF, "scheduled_rows": [accepted], "occurred_rows": [accepted],
                "close_meeting_outcomes": OUTCOMES}
        rows = [prior,
                meeting("space", 16, lead="one", title="VP FOLLOW UP"),
                meeting("hyphen", 17, lead="one", title="VP Follow-up"),
                meeting("compound", 18, lead="one", title="VP Followup"),
                meeting("secondCall", 19, lead="one", title="VP Second Call"),
                meeting("shortcut", 20, lead="one", title="VP F/U"),
                meeting("generic", 21, lead="one", title="Prospect X Vendingpreneurs")]
        prepared = prepare_followups(data, SharedCloseMeetings(rows), {"reps": REPS})
        self.assertEqual({row["activity_id"] for row in prepared[3]},
                         {"acti_space", "acti_hyphen", "acti_compound"})

    def test_mismatched_drawer_fails_release_validation(self):
        board, details, _ = self.report()
        details[ALICE]["slots"].pop()
        with self.assertRaisesRegex(ValueError, "drawer counts"):
            verify_followup_evidence(board, {"month": details})


if __name__ == "__main__":
    unittest.main()
