from datetime import date, datetime
from pathlib import Path
import sys
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from build_shared_mtd import cash_evidence, earlier_won_rows

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "mtd/v2"))


class EarlierMtdWinsTests(TestCase):
    def test_preserves_cash_inputs_and_reads_no_booking_evidence(self):
        cutoff = datetime(2026, 12, 1, tzinfo=ZoneInfo("America/Los_Angeles"))
        start = date(2026, 11, 27)
        won = [
            {"id":"one", "lead_id":"lead-one", "user_id":"active", "value":42500, "currency":"USD"},
            {"id":"two", "lead_id":"lead-one", "user_id":"active", "value":"5,000", "currency":""},
            {"id":"nonusd", "lead_id":"lead-two", "user_id":"active", "value":10000, "currency":"CAD"},
            {"id":"excluded", "lead_id":"lead-two", "user_id":"excluded", "value":10000, "currency":"USD"},
            {"id":"unbound", "lead_id":None, "user_id":"active", "value":10000, "currency":"USD"},
        ]

        class Reader:
            def pages(self, resource, parameters):
                assert resource == "opportunity/"
                assert parameters["date_won__gte"] == "2026-11-27"
                assert parameters["date_won__lte"] == "2026-11-30"
                assert parameters["status_type"] == "won"
                return won

        reader = Reader()
        with (patch("build.RULES", {"excluded_closers":["excluded"]}),
              patch("build.fetch_lead", return_value={"display_name":"Sample lead", "qualified":"Yes"}) as read_lead,
              patch("lane2_mtd_shared_source.read_shared_bookings", side_effect=AssertionError("booking access"))):
            projected = earlier_won_rows(reader, start, cutoff)
        read_lead.assert_called_once_with(reader, "lead-one")
        self.assertEqual(cash_evidence(reader, projected, start, cutoff), [
            {**won[0], "lead_name":"Sample lead", "lead_qualified":True, "reporting_revenue":425.0},
            {**won[1], "lead_name":"Sample lead", "lead_qualified":True, "reporting_revenue":50.0},
        ])
