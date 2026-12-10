from datetime import date
import unittest

from rep_close_rate import build_windows


class CloseRateBySourceTest(unittest.TestCase):
    def test_source_totals_use_the_same_deduplicated_bookings_and_independent_wins(self):
        def booking(lead, appointment, rep, day):
            return {"lead_id": lead, "activity_id": appointment, "rep_id": rep, "outcome": "show",
                    "booked_at": f"2026-11-{day:02d}T09:00:00-08:00",
                    "starts_at": f"2026-11-{day:02d}T10:00:00-08:00"}

        def win(lead, opportunity, rep):
            return {"lead_id": lead, "opportunity_id": opportunity, "rep_id": rep, "date_won": "2026-11-18"}

        source = {
            "roster": {"rep-a": "Rep A", "rep-b": "Rep B"},
            "bookings": [booking("lead-social", "booking-original", "rep-a", 12),
                         booking("lead-social", "booking-repeat", "rep-b", 18),
                         booking("lead-unknown", "booking-unknown", "rep-b", 15)],
            "wins": [win("lead-social", "opportunity-social", "rep-b"),
                     win("lead-referral", "opportunity-referral", "former-rep")],
            "lead_sources": {"lead-social": "Social", "lead-referral": "Referral"},
        }
        report, _ = build_windows(source, "2026-11-20T17:00:00-08:00", date(2026, 11, 10))
        groups = report["selected"]["groups"]
        self.assertEqual(groups["team"]["by_source"], [
            {"source": "Social", "booked": 1, "wins": 1, "rate": 100.0},
            {"source": "Unattributed", "booked": 1, "wins": 0, "rate": 0.0},
            {"source": "Referral", "booked": 0, "wins": 1, "rate": None},
        ])
        for group in groups.values():
            for total in ("booked", "wins"):
                self.assertEqual(sum(row[total] for row in group["by_source"]), group[total])
        self.assertEqual(groups["rep-a"]["by_source"][0]["wins"], 0)
        self.assertEqual(groups["rep-b"]["by_source"][-1]["booked"], 0)
        self.assertEqual(groups["historical"]["by_source"][0]["rate"], None)
        self.assertEqual({field for row in groups["team"]["by_source"] for field in row},
                         {"source", "booked", "wins", "rate"})
        self.assertNotIn("by_source", report["trailing"]["groups"]["team"])

        del source["lead_sources"]
        original_report, _ = build_windows(source, "2026-11-20T17:00:00-08:00", date(2026, 11, 10))
        self.assertNotIn("by_source", original_report["selected"]["groups"]["team"])
